/**
 * @typedef {Object} RadioArtworkView
 * @property {string|null} playlistId Drawing identity, independent of a status request.
 * @property {number|undefined} recordingId Recording on the turntable.
 * @property {{position:number, duration:number, nextId?:number, nextDuration?:number}|null} timeline
 * @property {boolean} visible Whether the Radio panel is displayed.
 * @property {boolean} moving Whether the session allows artwork motion.
 * @property {number} connectedSlot Hover/focus preview or the active direction.
 * @property {number} directionCount Number of displayed queue directions.
 *
 * Presentation mixin: the host supplies a readonly artworkView, Alpine $refs
 * and $nextTick. It owns geometry, DOM measurements, motion and saved drawings;
 * it never reads session payloads or starts requests. Compose its property
 * descriptors so computed geometry remains reactive rather than being copied.
 */
function radioArtwork() {
  let satellites, flex, contactPhase;
  let waves, waveCanvas, coverUrl, suspended = false;
  const steps = 512;
  let backgroundSince = null;
  const hiddenPoints = new Float32Array(2*(steps+1)), hiddenDepth = new Float32Array(steps+1);
  const {cos, sin, PI} = Math, tau = 2 * PI;
  let activeStream = 0;
  // The live stream carries RMS and peak on a logarithmic 0..254 scale.
  // Keep the order of the ten half-seconds so a swell and its reversal
  // draw different contours even with identical overall loudness.
  const neutral = () => ({energy: 0, variation: 0, spread: .79, fade: 0, hue: 0, wheels: []});
  let sound = neutral(), target = neutral(), recording, play;
  let figure, figureSeed, figureTrack, upcoming;
  const secondsPerRadian = 720 / tau;
  const driftSpeed = .00325;
  const slowDrift = .0011;
  const samples = [];
  function clearSound() {
    samples.length = 0;
    recording = play = null;
    target = neutral();
  }
  function hearLevels(id, packets, alternateId = null) {
    for (const packet of packets) {
      if (!packet.recording_id || (packet.recording_id !== id && packet.recording_id !== alternateId)) continue;
      const targetId = packet.recording_id;
      if (recording !== targetId || play !== packet.play_id) clearSound();
      recording = targetId;
      play = packet.play_id;
      for (const [index, rms, peak] of packet.levels) {
        const last = samples.at(-1);
        if (last?.index === index) samples.pop();
        else if (last && index !== last.index + 1) samples.length = 0;
        samples.push({index, rms, peak, level: Math.tanh((rms - 177) / 46), crest: Math.tanh((peak - rms) / 48)});
        if (samples.length > 10) samples.shift();
      }
      if (!samples.length) continue;
      const n = samples.length;
      const energy = samples.reduce((sum, s) => sum + s.level, 0) / n;
      const attack = samples.reduce((sum, s) => sum + s.crest, 0) / n;
      const variation = Math.tanh(3 * samples.slice(1).reduce((sum, s, i) =>
        sum + Math.abs(s.level - samples[i].level), 0) / n);
      // Hash the ordered bytes, before compression. Even two sustained notes
      // with nearly equal levels can set the wheels at very different angles.
      const seed = samples.reduce((hash, s) => Math.imul(hash ^ (s.rms << 8 | s.peak), 16777619), 2166136261);
      target = {energy, variation, fade: 3 - 1.6 * energy - 1.4 * variation,
        spread: .79 + .15 * energy + .09 * variation,
        hue: 12 * Math.tanh(energy + attack - .45 + samples.at(-1).level - samples[0].level),
        wheels: wheelSettings(seed, energy, variation, attack)};
    }
  }
  function easeSound(ms) {
    const amount = 1 - Math.exp(-ms / 5200);
    for (const key of ['energy', 'variation', 'fade', 'hue'])
      sound[key] += (target[key] - sound[key]) * amount;
    const rise = (target.spread - sound.spread) * amount;
    sound.spread += Math.max(-ms * .00001, Math.min(ms * .00001, rise));
    // Ease velocity as well as position. Successive half-second windows can
    // pull in opposite directions, but the pen should coast through the turn.
    const acceleration = 1 - Math.exp(-ms / 2200);
    target.wheels.forEach((goal, i) => {
      const wheel = sound.wheels[i];
      const arc = goal.angle - wheel.angle;
      // Bound each contribution by its travel at the outermost stroke.
      const glide = (key, delta, scale) => {
        const limit = .0012 / scale;
        const desired = Math.max(-limit, Math.min(limit, delta * amount / ms));
        const speed = wheel.velocity[key] || 0;
        wheel.velocity[key] = speed + (desired - speed) * acceleration;
        wheel[key] += wheel.velocity[key] * ms;
      };
      glide('angle', Math.atan2(Math.sin(arc), Math.cos(arc)), wheel.radius);
      glide('radius', goal.radius - wheel.radius, 1);
      glide('fan', goal.fan - wheel.fan, wheel.radius * 6.5);
    });
  }
  // The browser can suspend animation frames entirely. Integrate on audio
  // and playback events, consuming any remaining interval on return. Use
  // the old figure before changing tracks so the morph starts where it got to.
  function advanceBackground(model) {
    if (backgroundSince === null) return;
    const now = performance.now();
    const elapsed = now-backgroundSince;
    if (elapsed <= 0) return;
    backgroundSince = now;
    easeSound(elapsed);
    model.artworkPhase += elapsed/(1000*secondsPerRadian);
    for (let i = 0; i < figure.lines.length; ++i) model.waveLine(i, hiddenPoints, hiddenDepth);
  }
  // Choose the shape and its areas of motion once per seed.
  const generator = seed => {
    let value = seed;
    return () => {
      value = (value + 0x6D2B79F5) | 0;
      let bits = Math.imul(value ^ value >>> 15, 1 | value);
      bits ^= bits + Math.imul(bits ^ bits >>> 7, 61 | bits);
      return ((bits ^ bits >>> 14) >>> 0) / 4294967296;
    };
  };
  const rhythms = seed => {
    const random = generator(seed);
    return [1, Math.SQRT1_2, 1 / Math.sqrt(5), 1 / Math.sqrt(3), Math.SQRT2]
      .map(rate => ({rate: rate * (.75 + random() * .25), offset: random() * Math.PI * 2}));
  };
  function wheelSettings(seed, energy, variation, attack) {
    const random = generator(seed);
    return [132, 78, 42, 20].map((radius, i) => ({
      angle: random() * Math.PI * 2,
      // Strong transients bring out the smaller, faster curls.
      radius: radius * (.7 + .52 * random() + .1 * energy + i * (.09 * variation + .06 * attack)),
      fan: (.034 + random() * .094) * (i % 2 ? -1 : 1),
    }));
  }
  // 3D projection constants shared across outline baking, loop alignment,
  // and per-frame evolution so the whole sculpture sits in real 3D space.
  const zCenter = -.38, zScale = .14, worldScaleX = .55, worldScaleY = .68 * .79;
  const clamp01 = v => Math.max(0, Math.min(1, v));
  const smoothstep = (e0, e1, x) => {
    const t = clamp01((x - e0) / (e1 - e0));
    return t * t * (3 - 2 * t);
  };
  const rotate3D = (x, y, z, rx, ry, rz) => {
    if (rx) {
      const cx = cos(rx), sx = sin(rx), ny = y * cx - z * sx;
      z = y * sx + z * cx;
      y = ny;
    }
    if (ry) {
      const cy = cos(ry), sy = sin(ry), nx = x * cy + z * sy;
      z = -x * sy + z * cy;
      x = nx;
    }
    if (rz) {
      const cz = cos(rz), sz = sin(rz), nx = x * cz - y * sz;
      y = x * sz + y * cz;
      x = nx;
    }
    return [x, y, z];
  };
  // Order rows outward from center so reducing strands preserves symmetry
  // and host selection stays deterministic across seeds and tracks.
  const strandPriority = [7, 6, 3, 10, 1, 12, 5, 8, 2, 11, 0, 13, 4, 9];
  const strandRank = Array.from({length: 14}, (_, i) => strandPriority.indexOf(i));
  const hostForRow = (row, activeCount) => {
    const limit = Math.max(1, Math.min(14, Math.floor(activeCount)));
    if (strandRank[row] < limit) return row;
    let best = 7, bestDist = Infinity;
    for (let h = 0; h < 14; h++) {
      if (strandRank[h] >= limit) continue;
      const dist = Math.abs(h - row) + Math.abs(h - 7) * .01;
      if (dist < bestDist) {
        bestDist = dist;
        best = h;
      }
    }
    return best;
  };
  // Closed contours with matching sample counts can morph smoothly across
  // strands, nested 3D geometric constructions, and continuous 3D mesh surfaces.
  const figures = [
    // 0: Concentric 3D rings. Exact XY circles at arrival, peeling into tilted 3D arcs.
    {name: 'concentric-rings', kind: 'nested', group: 0, trace: (t, i, f, n, a) => {
      const r = .39 + .61*f + .033*sin(a + n*f);
      return [r*cos(t+a), r*sin(t+a), .9*sin(a + 4*f)];
    }},
    // 1: 3D epitrochoid spirograph orbits weaving across depth.
    {name: 'spirograph-orbits', kind: 'strands', group: 1, strands: [6, 12], trace: (t, i, f, n, a) => {
      const b = t + a, loop = a - (n + 4)*t, r = .72 + .16*f, pen = .12 + .17*f;
      return [r*cos(b) + pen*cos(loop), r*sin(b) + pen*sin(loop), .95*sin((n + 5)*t + f*PI)];
    }},
    // 2: 3D starburst crown spokes spanning wide across the stage.
    {name: 'starburst-crown', kind: 'nested', group: 2, trace: (t, i, f, n, a) => {
      const r = .72 + .64*cos(14*t), b = a + t + .18*f + .36*r - .061*sin(14*t);
      return [r*cos(b), r*sin(b), .95*sin(t + a + 2*f)];
    }},
    // 3: 3D tilted meridian globe surface.
    {name: 'meridian-globe', kind: 'mesh', group: 3, trace: (t, i, f, n, a) => {
      const lat = (f - .5) * PI * .92, tilt = a + .35;
      const gx = cos(t)*cos(lat)*1.06, gy = sin(t)*cos(lat), gz = sin(lat)*1.05;
      return [gx*cos(tilt) - gy*sin(tilt), gx*sin(tilt) + gy*cos(tilt), gz];
    }},
    // 4: 3D three-arm galaxy spiral rising out of a domed core.
    {name: 'galaxy-spiral', kind: 'strands', group: 4, strands: [6, 12], trace: (t, i, f, n, a) => {
      const r = .68 + .49*cos(3*t), b = a + t + (r - .65)*2.7 + f*1.7;
      return [r*cos(b), r*sin(b), .92*sin(b + t) + .35*(f - .5)];
    }},
    // 5: Interlocking 3D triangle prisms stacked across depth.
    {name: 'triangle-prisms', kind: 'nested', group: 5, trace: (t, i, f, n, a) => {
      const side = t*3/tau, j = Math.floor(side), p = side - j;
      const b = a + j*tau/3 + (i%3)*tau/9 + .22*f;
      const r = .74 + .56*f;
      return [r*((1-p)*cos(b) + p*cos(b+tau/3)), r*((1-p)*sin(b) + p*sin(b+tau/3)),
        .88*sin(t*3 + i*tau/3) + .24*(f - .5)];
    }},
    // 6: 3D layered dahlia canopy surface.
    {name: 'dahlia-canopy', kind: 'mesh', group: 2, trace: (t, i, f, n, a) => {
      const b = t + a + .34*f, r = .38 + .58*f + .26*cos(n*t) + .09*cos(2*n*t + f*4);
      return [r*cos(b), r*sin(b), .72*cos(PI*f) + .42*sin(n*t + f*4)];
    }},
    // 7: Nested 3D superellipse vault turning from diamonds into squares.
    {name: 'superellipse-vault', kind: 'nested', group: 5, trace: (t, i, f, n, a) => {
      const power = .82 + 4*f, x = cos(t), y = sin(t);
      const r = (Math.abs(x)**power + Math.abs(y)**power)**(-1/power);
      const b = t + a + .45*f;
      return [r*cos(b), r*sin(b), .75*cos(PI*f) + .45*sin(4*t + f*4)];
    }},
    // 8: Closed 3D twisted torus tube skin.
    {name: 'twisted-torus', kind: 'mesh', group: 1, closedV: true, trace: (t, i, f, n, a) => {
      const phi = (n | 1)*t + tau*i/14, b = t + a, major = .78 + .34*cos(phi);
      return [major*cos(b), major*sin(b), .95*sin(phi)];
    }},
    // 9: Nested 3D fractal star relief shells.
    {name: 'fractal-star', kind: 'nested', group: 2, trace: (t, i, f, n, a) => {
      const b = t + a + .16*f;
      let r = .52 + .44*f;
      for (let k = 1; k <= 16; k *= 4) r += .21*Math.asin(cos(t*n*k))/k;
      return [r*cos(b), r*sin(b), .78*cos(n*t + 3*f) + .34*(f - .5)];
    }},
    // 10: 3D pleated silk curtain wave sheet.
    {name: 'pleated-silk', kind: 'mesh', group: 6, trace: (t, i, f, n, a) => {
      const x = 1.06*cos(t), fold = n*x + a;
      return [x, (.18 + .58*f)*sin(t) + .26*sin(fold), .95*cos(fold) + .22*(f - .5)];
    }},
    // 11: 3D nautilus chambered logarithmic spiral shell.
    {name: 'nautilus-shell', kind: 'mesh', group: 4, trace: (t, i, f, n, a) => {
      const u = (1 - cos(t))/2, b = a + 4.7*PI*u + .19*sin(t);
      const r = Math.exp(2.25*(u - 1))*(.56 + .72*f);
      return [r*cos(b), r*sin(b), .82*sin(PI*f)*(.5 + u) + .36*sin(t)];
    }},
    // 12: 3D scalloped lotus mandala crown (seed 141748124 maps here).
    {name: 'lotus-mandala', kind: 'nested', group: 2, trace: (t, i, f, n, a) => {
      const petal = (n + 6)*t, b = t + a;
      const r = .32 + .70*f + (.11 + .065*f)*cos(petal) + .028*cos(3*petal + f*tau);
      return [r*cos(b), r*sin(b), .65*sin(petal) + .55*cos(3*PI*f)];
    }},
    // 13: 3D fractal tree & writhing roots branching in 3 dimensions.
    {name: 'fractal-tree', kind: 'strands', group: 7, strands: [8, 14], trace: (t, i, f, n, a) => {
      const u = 2.5*(1 - cos(t));
      let x = .045*sin(t), y = 1, z = 0, b = .18*sin(a);
      for (let j = 0; j < 5 && j < u; ++j) {
        const length = .62*.81**j * Math.min(1, u - j);
        if (j) b += (((i + 1) >> (4 - j)) & 1 ? 1 : -1)*(.78 - .058*j);
        x += length*sin(b);
        y -= length*cos(b);
        z += length*sin(b*j + a)*1.25;
      }
      return [.86*x + .04*sin(4*u + a), 1.13*y - .12, z];
    }},
    // 14: 3D pinwheel aloe tendrils peeling from a raised core.
    {name: 'aloe-tendrils', kind: 'strands', group: 4, strands: [7, 14], trace: (t, i, f, n, a) => {
      const u = (1 - cos(t))*.5, b = a + i*tau/14 + u*(.65 + .13*n) + .21*sin(t);
      const r = .14 + u*(.82 + .21*(i%2));
      return [r*cos(b), r*sin(b), .88*cos(PI*u) + .34*sin(t)];
    }},
    // 15: 3D arching fern fronds with fine ruffled pinnae (seed 15 maps here).
    {name: 'fern-fronds', kind: 'strands', group: 7, strands: [10, 14], trace: (t, i, f, n, a) => {
      const j = Math.floor(i/2), side = i%2 ? 1 : -1, u = (1 - cos(t))/2;
      const x = -.96 + .24*j + (.32 + .04*j)*u;
      const y = .17*sin(3*x + a) + side*((1 - .105*j)*u + .16*sin(t)*(.72 + .28*cos(32*t)));
      return [x, y, .78*sin(3*x + a) + .45*side*sin(t)];
    }},
    // 16: 3D romanesco spiral cone studded with fractal turrets.
    {name: 'romanesco-cone', kind: 'mesh', group: 4, trace: (t, i, f, n, a) => {
      const b = t + a + f*1.35, crown = .15*cos(8*t) + .052*cos(32*t) + .016*cos(96*t);
      const r = (.16 + .86*f)*(1 + crown);
      return [r*cos(b), .76*r*sin(b) + .64*(f - .5), 1.0 - 2*f + .55*r*sin(b) + crown];
    }},
    // 17: 3D dendritic sixfold snowflake crystal tiers.
    {name: 'snowflake-crystal', kind: 'nested', group: 2, trace: (t, i, f, n, a) => {
      const b = t + a + .02*sin(PI*f), arm = Math.abs(sin(3*t));
      const r = (.39 + .8*f)*(1 - .73*arm**.55 + .12*cos(36*t) + .045*cos(108*t));
      return [r*cos(b), r*sin(b), .78*cos(6*t)*sin(f*PI) + .35*(f - .5) + .22*cos(36*t)];
    }},
    // 18: 3D saddle-shaped botanical leaf surface with venation ridges.
    {name: 'saddle-leaf', kind: 'mesh', group: 7, trace: (t, i, f, n, a) => {
      const u = cos(t), x = 1.04*u, span = Math.sqrt(Math.max(0, 1 - u*u));
      const y = (f - .5)*1.45*span*(.9 + .08*cos(18*t)) + .14*sin(3*x + a);
      const rib = .12*Math.abs(sin(f*13*PI))*span;
      return [x, y, .72*cos(3*x + a) - .55*y*y + rib];
    }},
    // 19: 3D braided river delta winding through a deep valley.
    {name: 'braided-river', kind: 'strands', group: 6, strands: [5, 11], trace: (t, i, f, n, a) => {
      const x = 1.09*cos(t), bank = sin(t)*(.09 + .34*f);
      const bend = 3*x + a + .54*sin(n*x);
      return [x, .55*sin(bend) + bank, .78*cos(bend) + .36*sin(t + f*PI)];
    }},
    // 20: 3D twin scaled serpents coiling around a torus.
    {name: 'coiled-serpents', kind: 'strands', group: 1, strands: [4, 10], trace: (t, i, f, n, a) => {
      const u = (1 - cos(t))/2, b = a + tau*u + (i%2)*PI, twist = (n - 1)*b + (i%2)*PI;
      const head = Math.exp(-(((u - .95)*28)**2));
      const flank = (1 + Math.floor(i/2))*.024*sin(t)*(1 + .14*cos(42*b) + 1.9*head);
      const r = .74 + .24*cos(twist) + flank;
      return [r*cos(b), r*sin(b), .84*sin(twist) + .22*cos(flank*9) + .3*head];
    }},
    // 21: 3D twin fiddlehead crosiers lifting out of their plane.
    {name: 'fiddlehead-crosiers', kind: 'strands', group: 4, strands: [6, 12], trace: (t, i, f, n, a) => {
      const side = i%2 ? 1 : -1, u = (1 - cos(t))/2;
      const b = (.3 + .5*sin(a)) + 3.8*PI*u;
      const r = (.59 + .025*Math.floor(i/2))*(1 - .91*u) + .012*sin(t);
      return [side*(.48 - r*cos(b)), side*(.15 + r*sin(b)), 1.05*side*(u - .5) + .42*sin(b)];
    }},
    // 22: 3D sunflower phyllotaxis spirals over a raised dome.
    {name: 'sunflower-dome', kind: 'strands', group: 4, strands: [8, 14], trace: (t, i, f, n, a) => {
      const u = (1 - cos(t))/2, side = i%2 ? 1 : -1;
      const b = a + Math.floor(i/2)*tau/7 + side*(u*4.8 + .14*sin(t));
      const r = .115 + .95*u;
      return [r*cos(b), r*sin(b), .95 - 1.15*r*r + .12*cos(34*t)];
    }},
    // 23: 3D horned dragon in flight with crest, horns, jaws, and spine ridges.
    {name: 'horned-dragon', kind: 'strands', group: 1, strands: [10, 14], trace: (t, i, f, n, a) => {
      const side = cos(a) < 0 ? -1 : 1, u = (1 - cos(t))/2;
      if (i === 6) return [side*(.818 + .029*cos(t)), .033 + .042*sin(t), 1.05 + .15*cos(t)];
      if (i === 5 || i === 7) {
        const high = i === 5;
        return [side*(.81 - .29*u + .025*sin(t)), .01 - (high ? .32 : .18)*u*u + .036*sin(t),
          (high ? .72 : 1.05) - .68*u];
      }
      if (i === 4 || i === 8) {
        const jaw = i === 8;
        return [side*(.64 + .39*u), .08 - .08*sin(PI*u) + (jaw ? .096 : .025) +
          (jaw ? .036 : .10)*sin(t)*(1.5 - u), .86 + .25*sin(t)];
      }
      const turns = (1 - u)*(n + 8)*.79;
      const x = -1.08 + 1.81*u, y = -.31*cos(turns) + .36*sin(turns*1.7) + .4*u**9;
      const spines = Math.max(0, -sin(t)) * Math.max(0, cos(46*t))**4;
      const girth = (.085 + .15*u)*(.15 + .85*Math.abs(2*f - 1));
      return [side*(x + .09*sin(t)*cos(turns)), y + girth*(sin(t) - .54*spines),
        .78*cos(turns) + .38*cos(PI*f)];
    }},
    // 24: Nested 3D rotated cube / hypercube frames stepping through Z depth.
    {name: 'nested-cubes', kind: 'nested', group: 5, trace: (t, i, f, n, a) => {
      const p = (t*4/tau) % 1, side = Math.floor(t*4/tau);
      const b = a + f*.9 + side*PI/2, r = .36 + .72*f;
      const x0 = r*cos(b), y0 = r*sin(b), x1 = r*cos(b + PI/2), y1 = r*sin(b + PI/2);
      return [x0 + (x1 - x0)*p, y0 + (y1 - y0)*p, 1.0 - 2*f + .22*sin(4*t + a)];
    }},
    // 25: 3D Mobius ribbon surface with double-cover periodicity.
    {name: 'mobius-ribbon', kind: 'mesh', group: 6, trace: (t, i, f, n, a) => {
      const w = (f - .5)*.68, twist = t + a, r = .86 + w*cos(twist*.5)*cos(t);
      const u = t, b = u + a;
      return [(.76 + w*cos(t)) * cos(b), (.76 + w*cos(t)) * sin(b),
        w*sin(t) * 1.25 + .48*sin(2*t + f)];
    }},
    // 26: 3D trefoil / torus knot braid (low strand count flagship).
    {name: 'trefoil-braid', kind: 'strands', group: 1, strands: [3, 9], trace: (t, i, f, n, a) => {
      const p = (n % 2) + 2, q = p + 1, braid = tau*i/14;
      const u = t + a*.3, tube = .24*cos(q*u + braid) + .64;
      return [tube*cos(p*u + .06*sin(braid)), tube*sin(p*u + .06*cos(braid)),
        .82*sin(q*u + braid) + .26*cos(p*u)];
    }},
    // 27: Nested 3D octahedron bipyramid diamond rings.
    {name: 'nested-octahedra', kind: 'nested', group: 5, trace: (t, i, f, n, a) => {
      const seg = t*4/tau, j = Math.floor(seg), p = seg - j;
      const scale = .28 + .78*sin(PI*(.12 + .76*f));
      const ang = a + j*PI/2 + .24*cos(PI*f), r = 1.05*scale;
      const x = r*((1-p)*cos(ang) + p*cos(ang+PI/2));
      const y = r*((1-p)*sin(ang) + p*sin(ang+PI/2));
      return [x, y, 1.05*(1 - 2*f) + .28*cos(4*t)];
    }},
    // 28: 3D hyperbolic paraboloid architectural saddle surface.
    {name: 'hyperbolic-saddle', kind: 'mesh', group: 6, trace: (t, i, f, n, a) => {
      const r = .24 + .86*f, b = t + a, x = r*cos(b), y = r*sin(b);
      return [x*1.04, y, .98*(x*x - y*y) + .18*sin((n + 2)*t)];
    }},
    // 29: 3D Lichtenberg lightning / vascular multi-branch tree.
    {name: 'lichtenberg-bolts', kind: 'strands', group: 7, strands: [6, 14], trace: (t, i, f, n, a) => {
      const u = (1 - cos(t))/2, side = i < 7 ? -1 : 1, row = i % 7;
      const x = side*(u * (1.12 - .06*row)) + .08*sin(21*u + i + a)*u;
      const y = (row - 3)*.22*u + .18*sin(11*u + a + i*1.3)*u + .05*sin(33*u);
      return [x, y, .88*cos(9*u + i*.9 + a)*u + (row - 3)*.12];
    }},
    // 30: Nested 3D pentagram / fivefold golden star vault.
    {name: 'pentagram-vault', kind: 'nested', group: 2, trace: (t, i, f, n, a) => {
      const step = t*5/tau, p = step - Math.floor(step), j = Math.floor(step);
      const a0 = a + j*2*tau/5 + .15*f, a1 = a0 + 2*tau/5, r = .36 + .74*f;
      return [r*((1-p)*cos(a0) + p*cos(a1)), r*((1-p)*sin(a0) + p*sin(a1)),
        .85*(f - .5) + .45*sin(5*t + a)];
    }},
    // 31: 3D conch / spiral vortex funnel receding into depth.
    {name: 'vortex-funnel', kind: 'mesh', group: 4, trace: (t, i, f, n, a) => {
      const radial = .16 + .94*f, b = t + a + (1 - f)*2.8;
      const flute = 1 + .14*cos((n + 3)*t);
      return [radial*flute*cos(b), radial*flute*sin(b), 1.05*(1 - 2*f**.65) + .24*sin((n + 3)*t)];
    }},
    // 32: 3D underwater coral tendrils swaying across depth.
    {name: 'coral-tendrils', kind: 'strands', group: 7, strands: [5, 12], trace: (t, i, f, n, a) => {
      const u = (1 - cos(t))/2, arm = i*tau/14 + a;
      const r = .15 + .95*u, sway = arm + .55*sin(4*u + f*PI) + .18*cos(13*u);
      return [r*cos(sway), r*sin(sway)*.88 + .18*(u - .5), .92*cos(3*u + arm) - .25*u];
    }},
    // 33: Nested 3D hexagonal honeycomb corridor.
    {name: 'hex-tunnel', kind: 'nested', group: 5, trace: (t, i, f, n, a) => {
      const seg = t*6/tau, j = Math.floor(seg), p = seg - j;
      const b = a + j*tau/6 + .32*f, r = .3 + .78*f;
      return [r*((1-p)*cos(b) + p*cos(b+tau/6)), r*((1-p)*sin(b) + p*sin(b+tau/6)),
        1.05*(2*f - 1) + .22*sin(6*t)];
    }},
    // 34: 3D jellyfish / anemone undulating translucent bell surface.
    {name: 'jellyfish-bell', kind: 'mesh', group: 3, trace: (t, i, f, n, a) => {
      const arch = sin(f*PI*.68), skirt = 1 + .11*sin((n + 4)*t + a);
      const r = (1.02*arch + .1)*skirt, b = t + a;
      return [r*cos(b), .82*cos(f*PI*.72) + .12*sin((n + 4)*t) - .1, r*sin(b)*.75 + .22*cos(b)];
    }},
    // 35: 3D double-helix ribbon strands sweeping cleanly across the canvas.
    {name: 'double-helix', kind: 'strands', group: 1, strands: [4, 8], trace: (t, i, f, n, a) => {
      const x = 1.08*cos(t), side = i%2 ? 1 : -1;
      const twist = (n + 1)*x + a + side*PI/2 + .22*(i - 6.5);
      return [x, (.34 + .28*f)*sin(twist) + .12*sin(t), .92*cos(twist)];
    }},
    // 36: Golden-ratio nested Fibonacci circles stepping through a 3D spiral axis.
    {name: 'fibonacci-circles', kind: 'nested', group: 0, trace: (t, i, f, n, a) => {
      const r = .24 + .76*(f**.85), off = (1 - f)*.28, ang = a + f*2.4;
      return [off*cos(ang) + r*cos(t + a), off*sin(ang) + r*sin(t + a), 1.0*(f - .5) + .35*cos(t + ang)];
    }},
    // 37: 3D Klein-bottle figure-8 immersion surface (closed periodic surface).
    {name: 'klein-figure8', kind: 'mesh', group: 1, closedV: true, trace: (t, i, f, n, a) => {
      const u = t + a, v = tau*i/14;
      const c = .78 + cos(u/2)*sin(v) - sin(u/2)*sin(2*v);
      const half = c + .25*(cos(u)*sin(v) + sin(u)*sin(2*v));
      return [.82*cos(u)*(.92 + .35*sin(v)), .82*sin(u)*(.92 + .35*cos(v)),
        .92*sin(u)*sin(v) + .45*cos(2*v + u)];
    }},
    // 38: 3D carved serpentine relief weave (from gallery 1).
    {name: 'serpent-weave', kind: 'strands', group: 1, strands: [6, 12], trace: (t, i, f, n, a) => {
      const x = 1.08*cos(t), phase = 3*x + a + (i%2 ? 0 : PI);
      const y = (f - .5)*1.28 + .28*sin(phase) + .06*sin(t)*(i%2 ? 1 : -1);
      return [x, y, .88*cos(phase) + .22*sin(7*x + f*tau)];
    }},
    // 39: Nested 3D origami chevron ziggurat rings.
    {name: 'origami-ziggurat', kind: 'nested', group: 6, trace: (t, i, f, n, a) => {
      const teeth = 1 - 2*Math.abs(2*((t*(n + 2)/tau)%1) - 1);
      const r = (.36 + .62*f)*(1 + .24*teeth), b = t + a;
      return [r*cos(b), r*sin(b), .85*(2*f - 1) + .45*teeth];
    }},
    // 40: 3D spiral aloe rosette sculpted surface with keeled phyllotaxis ridges.
    {name: 'aloe-rosette-mesh', kind: 'mesh', group: 4, trace: (t, i, f, n, a) => {
      const petal = (n + 5)*t + f*2.6, keel = Math.abs(cos(petal*.5));
      const r = (.18 + .88*f)*(.78 + .26*keel), b = t + a + f*.55;
      return [r*cos(b), r*sin(b), .82*cos(PI*f) + .48*keel - .24];
    }},
    // 41: Nested 3D astroid hypocycloid compass shells.
    {name: 'astroid-compass', kind: 'nested', group: 5, trace: (t, i, f, n, a) => {
      const s = .34 + .76*f, x0 = s*cos(t)**3, y0 = s*sin(t)**3;
      const b = a + .18*f, x = x0*cos(b) - y0*sin(b), y = x0*sin(b) + y0*cos(b);
      return [x*1.06, y*1.06, .88*(x0*x0 - y0*y0) + .35*(f - .5)];
    }},
    // 42: 3D labyrinthine brain-coral relief surface.
    {name: 'coral-labyrinth', kind: 'mesh', group: 7, trace: (t, i, f, n, a) => {
      const b = t + a, wave = .18*sin(5*b + 4*f*PI) + .12*cos(9*b - 3*f*PI);
      const r = .24 + .82*f + .16*wave;
      return [r*cos(b), r*sin(b), .72*cos(PI*f) + 2.2*wave];
    }},
    // 43: Nested 3D cosmic serpent mandala rings framed by undulating arcs.
    {name: 'cosmic-mandala', kind: 'nested', group: 0, trace: (t, i, f, n, a) => {
      const b = t + a, outer = f > .7 ? .18*sin(6*t + f*PI) : .08*cos((n + 4)*t);
      const r = .32 + .72*f + outer;
      return [r*cos(b), r*sin(b), .64*sin(4*t + f*PI) + .55*(f - .5)];
    }},
    // 44: 3D sculpted spirograph ripple sheet spanning full width (seed 284 maps here).
    {name: 'spirograph-sheet', kind: 'mesh', group: 6, trace: (t, i, f, n, a) => {
      const x = 1.08*cos(t), ripple = sin(9*t + f*PI + a), curl = cos((n + 10)*t + a);
      const y = (f - .5)*1.08 + .32*sin(t)*(1 + .35*ripple) + .12*curl;
      return [x, y, .76*sin(3*x + f*PI) + .42*curl];
    }},
    // 45: 3D peacock plume fountain with delicate eye loops.
    {name: 'peacock-plume', kind: 'strands', group: 4, strands: [7, 14], trace: (t, i, f, n, a) => {
      const fan = (f - .5)*2.1 + a*.15, u = (1 - cos(t))/2;
      const eye = .14*Math.exp(-(((u - .85)*6)**2))*sin(6*t);
      const r = 1.08*u, b = fan + .22*sin(PI*u) + eye;
      return [r*sin(b), 1.05*(.55 - 1.35*u*u + .75*u + eye), .88*cos(PI*u) + .35*sin(3*fan)];
    }},
    // 46: Nested 3D geodesic radiolarian dome ribs.
    {name: 'geodesic-dome', kind: 'nested', group: 3, trace: (t, i, f, n, a) => {
      const lat = (f - .5)*PI*.88, ribs = 1 + .14*Math.abs(cos((n + 2)*t));
      const r = 1.02*cos(lat)*ribs, b = t + a;
      return [r*cos(b), r*sin(b), 1.05*sin(lat) + .22*cos(2*(n + 2)*t)];
    }},
    // 47: 3D catenoid / hourglass minimal surface flaring at both bells.
    {name: 'catenoid-hourglass', kind: 'mesh', group: 3, trace: (t, i, f, n, a) => {
      const v = (f - .5)*2.1, waist = .34 + .52*v*v, b = t + a + .35*v;
      return [waist*1.12*cos(b), .88*v + .16*sin(n*t)*cos(v), waist*.96*sin(b) + .28*cos(2*t)];
    }},
  ];
  function shapeParams(seed) {
    const random = generator(seed ^ 0xA511E9B3);
    const family = seed % figures.length, spec = figures[family];
    const n = 4 + Math.floor(random()*5), a = random()*tau;
    const rings = family === 0;
    const pitch = rings ? 0 : (random() - .5) * .95;
    const yaw = rings ? 0 : (random() - .5) * 1.1;
    const [minS, maxS] = spec.strands || [14, 14];
    const baseStrands = spec.kind === 'strands'
      ? minS + Math.floor(random() * (maxS - minS + 1))
      : 14;
    return {random, family, spec, trace: spec.trace, n, a, pitch, yaw, baseStrands};
  }
  function logSeed(event, seed, recordingId, extra = {}) {
    if (typeof console === 'undefined' || typeof console.info !== 'function') return;
    const {family, spec, baseStrands} = shapeParams(seed);
    console.info('[radio-artwork]', event, {
      seed,
      family,
      name: spec.name,
      kind: spec.kind,
      strands: baseStrands,
      recordingId,
      ...extra,
    });
  }
  function makeFigure(seed, origin, alignment = [], fromKind = null) {
    const {random, family, spec, trace, n, a, pitch, yaw, baseStrands} = shapeParams(seed);
    const rings = family === 0;
    // Local oscillators overlap in the plane of the seed. Bake their
    // influence once so nearby points travel together, even on other lines.
    const fields = Array.from({length: 3 + Math.floor(random()*3)}, (_, j) => {
      const heading = a + tau*j/4 + random()*.7;
      return {x: .78*cos(heading), y: .78*sin(heading), width: .38 + random()*.42,
        rate: 4 + random()*6, offset: random()*tau, dx: 0, dy: 0};
    });
    const rawPaths = Array.from({length: 14}, (_, i) => {
      const host = spec.kind === 'strands' && strandRank[i] >= baseStrands
        ? hostForRow(i, baseStrands) : i;
      const f = host / 13;
      return Array.from({length: steps}, (_, k) => {
        const [x, y, z] = trace(k*tau/steps, host, f, n, a);
        return rings ? [x, y, z] : rotate3D(x, y, z, pitch, yaw, 0);
      });
    });
    if (!alignment || alignment.length !== 14) {
      const shared = origin ? alignSurface(origin, rawPaths, 1, rings).order : [0, 1];
      alignment = Array.from({length: 14}, () => [...shared]);
    }
    const lines = rawPaths.map((path, i) => {
      // Keep one shared seam and winding across all 14 rows so adjacent rows
      // stay stitched cleanly for mesh and nested surfaces after morphing.
      const [offset, direction] = alignment[i];
      const coords = new Float32Array((steps + 1)*3);
      const weights = new Float32Array((steps + 1)*fields.length);
      const pace = new Float32Array(steps + 1);
      for (let k = 0; k <= steps; k++) {
        const [x,y,z] = path[(steps + offset + direction*k) % steps];
        coords[3*k] = x;
        coords[3*k+1] = y;
        coords[3*k+2] = z;
        let strongest = 0;
        for (let j = 0; j < fields.length; j++) {
          const field = fields[j];
          const weight = Math.exp(-((x-field.x)**2 + (y-field.y)**2) / field.width**2);
          weights[k*fields.length+j] = weight;
          strongest = Math.max(strongest, weight);
        }
        pace[k] = slowDrift + (driftSpeed-slowDrift)*strongest;
      }
      return {coords, weights, pace, offset, direction, position: origin?.[i], phase: null};
    });
    return {lines, fields, alignment, rings, angle: a, family,
      kind: spec.kind, closedV: !!spec.closedV, strands: spec.strands || [14, 14],
      baseStrands, pitch, yaw, fromKind: fromKind ?? spec.kind};
  }
  function alignSurface(origin, paths, aspect = 1, rings = false) {
    let best = Infinity, order, longest;
    const sx = rings ? .49 : worldScaleX, sy = rings ? .49 : worldScaleY*aspect;
    const rows = paths.length, stride = steps/paths[0].length;
    for (const direction of [1, -1]) {
      for (let offset = 0; offset < steps; offset += 8) {
        let sum = 0, peak = 0;
        for (let i = 0; i < rows; i++) {
          const source = origin[i], path = paths[i];
          for (let k = 0; k < steps; k += 8) {
            const [x,y,z] = path[((steps + offset + direction*k) % steps)/stride];
            const d = (source[4*k] - sx*x)**2 + (aspect*source[4*k+1] - sy*y)**2 +
              (aspect*(source[4*k+2] - zCenter - zScale*z))**2;
            sum += d;
            peak = Math.max(peak,d);
          }
        }
        // Give the longest journey more weight than the mean while keeping all
        // 14 rows on one coherent seam and winding direction.
        const cost = peak + .25*sum*8/(steps*rows);
        if (cost < best) {
          order = [offset, direction];
          longest = peak;
          best = cost;
        }
      }
    }
    return {order, longest};
  }
  function nextSeed(random = Math.random) {
    // Avoid following one silhouette with a close relative, e.g. two
    // radial flowers or two geometric weaves.
    const last = figures[figureSeed % figures.length].group;
    const choices = figures.map((_, i) => i).filter(i => figures[i].group !== last);
    const family = choices[Math.floor(random() * choices.length)];
    return Math.floor(random()*0x1000000) * figures.length + family;
  }
  function prepareFigure(plan, aspect, seconds) {
    const origin = figure.lines.map(line => line.position);
    if (!plan.alignment) {
      // With a short lead (e.g. an interlude), try a few other silhouettes
      // if this one needs impossibly long journeys. Only bake one mesh.
      const random = generator(plan.seed);
      const initialSeed = plan.seed;
      const budget = (driftSpeed * Math.max(0, seconds-8))**2;
      let best = Infinity;
      for (let trial = 0; trial < 6 && best > budget; trial++) {
        const seed = trial ? nextSeed(random) : plan.seed;
        const {family, spec, trace, n, a, pitch, yaw, baseStrands} = shapeParams(seed);
        const rings = family === 0;
        const paths = Array.from({length: 14}, (_, i) => {
          const host = spec.kind === 'strands' && strandRank[i] >= baseStrands
            ? hostForRow(i, baseStrands) : i;
          return Array.from({length: 64}, (_, k) => {
            const [x, y, z] = trace(k*tau/64, host, host/13, n, a);
            return rings ? [x, y, z] : rotate3D(x, y, z, pitch, yaw, 0);
          });
        });
        const {order, longest} = alignSurface(origin, paths, aspect, rings);
        if (longest < best) {
          best = longest;
          plan.seed = seed;
          plan.alignment = Array.from({length: 14}, () => [...order]);
        }
      }
      if (plan.seed !== initialSeed) logSeed('upcoming-adjusted', plan.seed, plan.id);
    }
    plan.shape = makeFigure(plan.seed, origin, plan.alignment, figure.kind);
  }
  function changeFigure(view, model) {
    const {recordingId: id, timeline} = view;
    if (id == null) return;
    const now = model.artworkPhase * secondsPerRadian;
    if (figureTrack != null && id !== figureTrack) {
      const plan = upcoming?.id === id ? upcoming : null;
      const prevKind = figure.kind;
      const origin = figure.lines.map((line, i) => {
        if (!line.position) model.waveLine(i);
        return line.position;
      });
      figureSeed = plan?.seed ?? nextSeed();
      figure = plan?.shape ?? makeFigure(figureSeed, origin, plan?.alignment, prevKind);
      figure.fromKind = prevKind;
      figure.arrival = plan?.arrival ?? now;
      figure.lines.forEach((line, i) => {
        line.position = origin[i];
        line.phase = model.artworkPhase;
        for (let j = 3; j < line.position.length; j += 4) line.position[j] = 1;
      });
      upcoming = null;
      logSeed('active', figureSeed, id, {fromKind: prevKind});
    }
    figureTrack = id;
    if (!timeline) return;
    const {position, duration, nextId, nextDuration} = timeline;
    const start = now - position;
    if (figure.arrival != null) figure.arrival = start + .3*duration;
    if (nextId == null || nextId === id || !(nextDuration > 0)) {
      upcoming = null;
      return;
    }
    if (upcoming?.id !== nextId) {
      upcoming = {id: nextId, seed: nextSeed()};
      logSeed('upcoming', upcoming.seed, nextId);
    }
    upcoming.arrival = start + duration + .3*nextDuration;
  }
  function activeStrandCount(fig) {
    if (!fig || fig.kind !== 'strands') return 14;
    const [minS, maxS] = fig.strands;
    return Math.max(minS, Math.min(maxS, fig.baseStrands + 2.2*sound.energy + 1.4*sound.variation));
  }
  function rowMergeAmount(fig, index) {
    if (!fig || fig.kind !== 'strands') return 0;
    const liveCount = activeStrandCount(fig);
    return clamp01(1 - (liveCount - strandRank[index]));
  }
  function kindProfile(fig, phase) {
    if (!fig) return {surface: 0, facet: 0, closed: 0};
    const erode = .5 + .5*sin(phase*3.2 + fig.angle);
    if (fig.kind === 'mesh') {
      // Mesh surfaces open lush and sculpted, then gradually erode into strands with variation.
      const peel = clamp01(.32*erode + .36*Math.max(0, sound.variation) - .18*sound.energy);
      return {surface: Math.max(.22, .95 - .55*peel), facet: 0, closed: fig.closedV ? 1 : 0};
    }
    if (fig.kind === 'nested') {
      // Nested shapes open crisp and faceted, then either spread or erode with the music.
      const swell = clamp01(.25 + .45*sound.energy - .25*sound.variation + .2*sin(phase*2.5 + fig.angle));
      return {surface: .42 + .42*swell, facet: 1, closed: 0};
    }
    // Strands open filamentous and spread into glowing translucent webbing on high-energy swells.
    const spread = clamp01((sound.energy + .55*Math.max(0, sound.variation) - .08)*1.35);
    return {surface: .72*spread, facet: 0, closed: 0};
  }
  const sameGeometry = (a, b, eps = 0.25) => {
    if (!a || !b) return false;
    const keysA = Object.keys(a), keysB = Object.keys(b);
    if (keysA.length !== keysB.length) return false;
    for (const k of keysA) {
      if (!Object.prototype.hasOwnProperty.call(b, k)) return false;
      const va = a[k], vb = b[k];
      if (typeof va === 'number' && typeof vb === 'number') {
        if (Math.abs(va - vb) > eps) return false;
      } else if (va !== vb) return false;
    }
    return true;
  };
  return {
    artworkPhase: 0, artworkSeed: 0, artworkRhythms: rhythms(0), artworkPlaylistId: null,
    artworkFrame: null, artworkRunning: false, _measureFrame: null,
    queueCenters: {},
    junctionX: null, junctionTarget: null, junctionFrame: null, junctionVelocity: 0,
    junctionHub: {x: 500, y: 56},
    drawingSpace: {width: 1200, historyHeight: 340, gapHeight: 112},
    waveBounds: null, waveLabel: false,
    get artworkFigure() {
      if (figureSeed == null) return null;
      const {family, spec, baseStrands} = shapeParams(figureSeed);
      let next = null;
      if (upcoming) {
        const up = shapeParams(upcoming.seed);
        next = {
          recordingId: upcoming.id,
          seed: upcoming.seed,
          family: up.family,
          name: up.spec.name,
          kind: up.spec.kind,
          strands: up.baseStrands,
        };
      }
      return {
        seed: figureSeed,
        family,
        name: spec.name,
        kind: spec.kind,
        strands: baseStrands,
        recordingId: figureTrack,
        upcoming: next,
      };
    },
    get waveFrame() {
      const {width, historyHeight, gapHeight} = this.drawingSpace;
      return this.waveBounds || {width, height: historyHeight + gapHeight};
    },
    fieldHub: {x: 0, y: 0, r: 0},
    fieldArea: {cx: 0, cy: 0, rx: 1, ry: 1},
    initArtwork() {
      this._artworkLevels = event => {
        const view = this.artworkView;
        advanceBackground(this);
        if (view.playlistId) hearLevels(view.recordingId, event.detail, view.liveRecordingId);
      };
      window.addEventListener('playback-levels', this._artworkLevels);
      this._artworkChanged = () => this.syncArtworkMotion();
      this._artworkLeaving = () => this.pauseArtworkMotion();
      document.addEventListener('visibilitychange', this._artworkChanged);
      window.addEventListener('pagehide', this._artworkLeaving);
      window.addEventListener('pageshow', this._artworkChanged);
    },
    destroyArtwork() {
      waveCanvas = null;
      waves?.dispose();
      waves = null;
      window.removeEventListener('playback-levels', this._artworkLevels);
      this.pauseArtworkMotion();
      cancelAnimationFrame(this._measureFrame);
      this._measureFrame = null;
      cancelAnimationFrame(this.junctionFrame);
      document.removeEventListener('visibilitychange', this._artworkChanged);
      window.removeEventListener('pagehide', this._artworkLeaving);
      window.removeEventListener('pageshow', this._artworkChanged);
    },
    syncArtworkSession() {
      const view = this.artworkView;
      const {playlistId, recordingId, liveRecordingId} = view;
      if (recording && recording !== recordingId && recording !== liveRecordingId) clearSound();
      if (playlistId !== this.artworkPlaylistId) {
        clearSound();
        sound = neutral();
      }
      if (!playlistId) {
        if (this.artworkPlaylistId) {
          this.pauseArtworkMotion();
          this.artworkPlaylistId = null;
          this.artworkPhase = 0;
          figure = upcoming = satellites = flex = contactPhase = null;
          try { sessionStorage.removeItem('radio-artwork'); } catch (_) {}
        }
        return;
      }
      if (playlistId === this.artworkPlaylistId) {
        changeFigure(view, this);
        return;
      }
      this.pauseArtworkMotion();
      let saved;
      try { saved = JSON.parse(sessionStorage.getItem('radio-artwork')); } catch (_) {}
      const resume = saved?.playlistId === playlistId && Number.isFinite(saved.phase) &&
        saved.phase >= 0 && saved.phase <= Number.MAX_SAFE_INTEGER &&
        Number.isInteger(saved.seed) && saved.seed >= 0 && saved.seed < 4294967296;
      this.artworkPlaylistId = playlistId;
      this.artworkPhase = resume ? saved.phase : 0;
      this.artworkSeed = resume ? saved.seed : Math.floor(Math.random() * 4294967296);
      this.artworkRhythms = rhythms(this.artworkSeed);
      figureSeed = resume && Number.isInteger(saved.figureSeed) ? saved.figureSeed >>> 0 : this.artworkSeed;
      figureTrack = resume ? saved.figureTrack : recordingId;
      if (resume && saved.sound) sound = saved.sound;
      else sound.wheels = wheelSettings(this.artworkSeed, 0, 0, 0).map(w => ({...w, velocity: {}}));
      // The seed selects a contour modulo the number of families.
      const restore = resume && saved.families === figures.length && saved.positions?.length === 14;
      figure = makeFigure(figureSeed, null, restore ? saved.alignment : undefined, restore ? saved.fromKind : undefined);
      logSeed(restore ? 'resume' : 'init', figureSeed, figureTrack);
      if (restore) {
        figure.lines.forEach((line, i) => {
          line.position = new Float64Array(saved.positions[i]);
          line.phase = this.artworkPhase;
          line.aspect = saved.aspect;
        });
      }
      figure.arrival = restore ? saved.arrival : undefined;
      upcoming = restore ? saved.upcoming : null;
      satellites = restore && Array.isArray(saved.satellites) && saved.satellites.length === 20 &&
        typeof saved.satellites[0]?.state === 'string' &&
        typeof saved.satellites[0]?.vx === 'number' &&
        Array.isArray(saved.satellites[0]?.rotation) ? saved.satellites : null;
      changeFigure(view, this);
    },
    pauseArtworkMotion() {
      backgroundSince = null;
      if (this.artworkFrame !== null && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(this.artworkFrame);
      }
      this.artworkFrame = null;
      this.artworkRunning = false;
      if (!this.artworkPlaylistId) return;
      if (figure.savedPhase === this.artworkPhase && figure.savedTrack === figureTrack) return;
      try {
        // A journey may outlast a song. Preserve the actual positions when
        // navigating away, including which points have reached the outline.
        const positions = figure.lines.every(line => line.position) ?
          figure.lines.map(line => Array.from(line.position)) : undefined;
        sessionStorage.setItem('radio-artwork', JSON.stringify({
          playlistId: this.artworkPlaylistId, phase: this.artworkPhase, seed: this.artworkSeed, figureTrack, figureSeed,
          alignment: figure.alignment, positions, aspect: figure.lines[0].aspect,
          families: figures.length, fromKind: figure.fromKind,
          familyKinds: figures.map(f => f.kind),
          arrival: figure.arrival, satellites, sound,
          upcoming: upcoming && {id: upcoming.id, seed: upcoming.seed, arrival: upcoming.arrival,
            alignment: upcoming.shape?.alignment ?? upcoming.alignment},
        }));
        figure.savedPhase = this.artworkPhase;
        figure.savedTrack = figureTrack;
      } catch (_) {}
    },
    syncArtworkMotion() {
      const view = this.artworkView;
      if (view.playlistId === this.artworkPlaylistId) advanceBackground(this);
      this.syncArtworkSession();
      if (!view.moving || !view.playlistId || typeof requestAnimationFrame !== 'function') {
        this.pauseArtworkMotion();
        return;
      }
      if (view.visible === false || document.hidden || suspended) {
        if (backgroundSince === null) {
          this.pauseArtworkMotion();
          backgroundSince = performance.now();
        }
        return;
      }
      backgroundSince = null;
      if (this.artworkFrame !== null) return;
      this.artworkRunning = true;
      let previous = performance.now();
      let cadence = 1000 / 60;
      const frame = now => {
        const view = this.artworkView;
        if (!view.moving || view.visible === false || document.hidden || suspended) {
          this.syncArtworkMotion();
          return;
        }
        const elapsed = now - previous;
        // Track the display's cadence, so slower renderers still move in
        // real time without replaying a long stall in a single frame.
        if (elapsed > 0) {
          cadence += (Math.min(100, elapsed) - cadence) * .12;
          const step = document.hasFocus?.() === false ? elapsed : Math.min(cadence, elapsed);
          easeSound(step);
          this.artworkPhase += step / (1000 * secondsPerRadian);
          // While the helix moves, its spring paints the latest geometry
          // after integration instead of displaying the preceding position.
          if (this.junctionFrame === null) this.drawWaves();
          previous = now;
        }
        this.artworkFrame = requestAnimationFrame(frame);
      };
      this.artworkFrame = requestAnimationFrame(frame);
    },
    async syncWaveCanvas(canvas, shown, active, url) {
      // Keep the GPU resources on Home tab switches, but stop drawing as
      // soon as navigation starts, including while the next panel loads.
      const wasSuspended = suspended;
      suspended = !shown;
      if (suspended !== wasSuspended) queueMicrotask(() => {
        if (canvas.isConnected) this.syncArtworkMotion();
      });
      if (!active) {
        waveCanvas = null;
        waves?.dispose();
        waves = null;
        this.waveLabel = false;
        return;
      }
      if (!shown) return;
      coverUrl = url;
      if (!waves) {
        waveCanvas = canvas;
        try {
          // Fetch the entire local module graph in parallel on On Air only.
          const [{createWaves}] = await Promise.all([import(canvas.dataset.module),
            import('/static/vendor/three.module.js'), import('/static/vendor/three.core.js')]);
          if (waveCanvas !== canvas || !canvas.isConnected || waves || suspended) return;
          waves = createWaves(canvas, steps, () => {
            if (!this.artworkRunning) this.drawWaves();
          });
        } catch (error) {
          console.warn('On Air WebGL initialization failed', error);
          return;
        }
      }
      waves?.setCover(coverUrl);
      // A cover or viewport change also needs one paint while paused.
      if (!this.artworkRunning) queueMicrotask(() => this.drawWaves());
    },
    drawWaves() {
      if (!waves || suspended || !this.waveBounds || !this.artworkPlaylistId || document.hidden) return;
      this.waveLabel = waves.render(this.waveFrame, this.recordHub, this.artworkPhase, this.waveInk,
        (index, points, depth) => this.waveLine(index, points, depth).opacity,
        this.artworkRunning, this.streamHelix(),
        (paths, radii, surfaceBands, surfaceClosed) => this.contactRecords(paths, radii, surfaceBands, surfaceClosed));
    },
    get waveInk() {
      // The whole drawing shares a fine line and one accent. Close the
      // accents into lines before changing between sheet, braid and facet.
      const phase = this.artworkPhase;
      const cycle = phase*1.4 + (sound.wheels[0]?.angle || 0)/tau + .14*sound.energy;
      const index = Math.floor(cycle);
      const open = Math.min(1, 9*Math.min(cycle-index, 1+index-cycle));
      const accent = ((index + this.artworkSeed)%3 + 3)%3;
      const shift = phase*4 + (sound.wheels[1]?.angle || 0) + sound.variation;
      const activeCount = activeStrandCount(figure);
      const merges = Array.from({length: 14}, (_, i) => rowMergeAmount(figure, i));
      const hostBoost = Array(14).fill(0);
      merges.forEach((m, i) => {
        if (m > .25) hostBoost[hostForRow(i, activeCount)] += m;
      });
      const widths = Array.from({length: 14}, (_, i) => {
        const weight = Math.max(0, Math.min(1, 1.5*cos(shift + i*tau*4/14)));
        const base = weight*weight*(3-2*weight)*open*open*(3-2*open);
        return Math.min(1, base + .28*Math.min(1, hostBoost[i]));
      });
      // Compute surface mesh controls, blending smoothly between fromKind, current, and upcoming.
      const now = phase * secondsPerRadian;
      const until = (figure?.arrival ?? 0) - now;
      const arriveMix = until > 0 && figure?.lines?.some(l => l.position?.[3])
        ? 1 - Math.min(1, until / 30) : 1;
      const fromProf = figure?.fromKind && figure.fromKind !== figure.kind
        ? kindProfile({kind: figure.fromKind, closedV: false, angle: figure.angle}, phase) : null;
      const curProf = kindProfile(figure, phase);
      let surface = fromProf ? fromProf.surface + (curProf.surface - fromProf.surface)*arriveMix : curProf.surface;
      let facet = fromProf ? fromProf.facet + (curProf.facet - fromProf.facet)*arriveMix : curProf.facet;
      let closed = curProf.closed;
      if (until <= 0 && upcoming?.shape) {
        const lead = Math.max(0, upcoming.arrival - now);
        const departMix = smoothstep(20, 0, lead);
        const upProf = kindProfile(upcoming.shape, phase);
        surface += (upProf.surface - surface)*departMix;
        facet += (upProf.facet - facet)*departMix;
        closed = closed*(1 - departMix) + upProf.closed*departMix;
      }
      const surfaceBands = Array.from({length: 14}, (_, b) => {
        const rA = b, rB = (b + 1) % 14;
        if (merges[rA] > .35 || (b < 13 && merges[rB] > .35)) return 0;
        const ripple = .5 + .5*sin(phase*3.6 + b*1.1 + (figure?.angle || 0));
        const bandGate = figure?.kind === 'nested' ? .76 + .24*ripple : .86 + .14*ripple;
        return clamp01(surface * bandGate);
      });
      const strandWeight = Math.max(.46, 1 - .52*surface*(1 - .5*facet));
      // Each corner follows a different eased wheel from the five-second
      // sample. Aim in viewport coordinates, then set cone cosine and power.
      const beams = [0, 1].map(side => {
        const angle = (sound.wheels[2+side]?.angle || 0) + phase*(side ? -2 : 2);
        return [(side ? .77 : .23) + .065*sin(angle), -.51 + .075*cos(angle),
          Math.min(.985, .91 + .024*sin(angle+.7) + .014*sound.variation),
          2.35 + .45*sound.energy + .32*cos(angle)];
      });
      const beamColor = [0, 1].map(side =>
        .5 + .5*sin((sound.wheels[side]?.angle || 0) + phase*(side ? 1.7 : -1.3) + .4*sound.energy));
      const w0 = sound.wheels[0]?.angle || 0, w1 = sound.wheels[1]?.angle || 0;
      const w2 = sound.wheels[2]?.angle || 0, w3 = sound.wheels[3]?.angle || 0;
      const warp = [phase*1.6 + w0, phase*2.3 + w1,
        .12 + .055*sound.energy + .025*sin(phase + w2),
        .085 + .055*sound.variation + .02*cos(phase*1.3 + w3)];
      const warpMorph = [
        phase*.9 + .5*w2,
        phase*1.15 + .5*w3,
        (.18 + .09*sound.energy) * sin(phase*.7 + .4*w0 - .3*w1),
        sin(phase*.8 + .4*w1 + .3*w2) * (.65 + .35*sound.variation),
      ];
      return {hue: sound.hue, beams, beamColor, warp, warpMorph,
        strength: 1 + .15 * sound.energy + .1 * sound.variation,
        widths, braid: accent === 1, facet: accent === 2,
        kind: figure?.kind || 'strands',
        activeStrands: activeCount,
        surfaceBands,
        surfaceClosed: closed,
        surfaceFacet: facet,
        surfaceWave: [phase*4 + (sound.wheels[1]?.angle || 0)*.3, .45 + .55*clamp01(sound.variation + .3)],
        strandWeight};
    },
    waveLine(index, points = new Float32Array((steps + 1) * 2), depth = new Float32Array(steps + 1)) {
      const line = index - 6.5;
      const merge = rowMergeAmount(figure, index);
      const mergeFade = 1 - smoothstep(.72, 1, merge);
      const visible = Math.max(0, Math.min(1, 7.5 - Math.abs(line) - sound.fade / 2)) * mergeFade;
      const {width, height} = this.waveFrame;
      const phase = this.artworkPhase;
      const {fields, rings} = figure;
      const curve = figure.lines[index];
      const {coords, weights, pace, offset, direction} = curve;
      const seconds = (phase - curve.phase) * secondsPerRadian;
      const fresh = curve.phase === null || seconds < 0;
      const position = curve.position ??= new Float64Array(4*(steps + 1));
      curve.phase = phase;
      if (figure.phase !== phase) {
        figure.phase = phase;
        for (const field of fields) {
          const t = field.offset + phase * field.rate;
          field.dx = .058 * sin(t + sound.wheels[0].angle);
          field.dy = .086 * cos(t * Math.SQRT1_2 + sound.wheels[1].angle);
        }
      }
      const spin = .32*sin(phase*.87) + .12*sin(sound.wheels[0].angle) + .065*cos(sound.wheels[1].angle);
      const c = cos(spin), s = sin(spin);
      const dRx = .28*sin(phase*1.1 + figure.angle) + .12*sin(sound.wheels[1].angle);
      const dRy = .34*cos(phase*.95 - figure.angle) + .14*cos(sound.wheels[0].angle);
      // Bend the same part of the seed on neighboring traces even when
      // their seams and winding were reordered for a shorter journey.
      const wheels = sound.wheels.map(({angle, radius, fan}, i) => {
        const frequency = tau * [3, -7, 17, -41][i] / steps;
        const start = angle + line*fan + phase*(i+1)*(rings ? 3 : .45) + frequency*offset;
        const step = frequency*direction;
        return {x: radius * cos(start), y: radius * sin(start), cos: cos(step), sin: sin(step)};
      });
      const spacing = 1 + line * (.007 + .005 * sound.energy + .003 * sound.variation);
      const bend = .00028 + .00015 * sound.variation;
      const aspect = height / width;
      const now = phase * secondsPerRadian;
      const until = (figure.arrival ?? 0) - now;
      // Prepare only one destination. Its sample order remains fixed through
      // the change of recording, including a navigation away and back.
      if (upcoming && !upcoming.shape && until <= 0 && figure.lines.every(l => l.position)) {
        prepareFigure(upcoming, aspect, upcoming.arrival-now);
      }
      const future = until <= 0 && upcoming?.shape;
      const goal = future && future.lines[index].coords;
      const lead = future && Math.max(0, upcoming.arrival - now);
      // The radius of a circle is measured in units of width on both axes.
      // Reproject it on resize instead of steering back from an ellipse.
      if (rings && curve.aspect && curve.aspect !== aspect) {
        for (let q = 1; q < position.length; q += 4) position[q] *= curve.aspect / aspect;
      }
      curve.aspect = aspect;
      const radius = .49 + .027*sin(phase*9 + figure.angle + index*.64 + sound.wheels[0].angle)
        + .018*sound.energy + .008*sound.variation*line/6.5;
      const activeCount = activeStrandCount(figure);
      const hostIndex = merge > .001 ? hostForRow(index, activeCount) : index;
      const hostCoords = hostIndex !== index ? figure.lines[hostIndex].coords : null;
      const hostMergingIn = !fresh && figure.kind === 'strands' && strandRank[index] >= figure.baseStrands;
      const spreadScale = (sound.spread / .79) * worldScaleY;
      for (let k = 0, p = 0, q = 0; k <= steps; k++, p += 3, q += 4) {
        let dx = 0, dy = 0, dz = 0;
        for (const wheel of wheels) {
          const {x, y, cos, sin} = wheel;
          dx += x;
          dy += y;
          dz += (x * sin + y * cos) * (sin < 0 ? -1 : 1);
          wheel.x = x * cos - y * sin;
          wheel.y = x * sin + y * cos;
        }
        const x = coords[p], y = coords[p+1], z = coords[p+2];
        const approaching = position[q+3];
        let tx, ty, tz = zCenter + zScale*z + line*.002;
        if (approaching || fresh) {
          tx = (rings ? .49 : worldScaleX)*x;
          ty = (rings ? .49/aspect : worldScaleY)*y;
        } else {
          // Let arcs peel away and wind back through the other rings. The
          // seed itself is circular; local bends start only after arrival.
          // Concentrate erosion near the seeded fields. Long arcs and
          // straight edges outside them retain the original construction.
          const wear = .12 + .88*(pace[k]-slowDrift)/(driftSpeed-slowDrift);
          const [rx, ry, rz] = rings ? [x, y, z] : rotate3D(x, y, z, dRx*wear, dRy*wear, spin);
          tx = (rings ? radius*rx : worldScaleX*spacing*rx) + wear*bend*dx;
          ty = (rings ? radius*ry/aspect : spreadScale*ry) + wear*bend*dy;
          tz = zCenter + zScale*rz + line*.002 + wear*.00022*dz;
          for (let j = 0; j < fields.length; j++) {
            const weight = weights[k*fields.length+j];
            tx += weight*fields[j].dx;
            ty += weight*fields[j].dy;
          }
          // When reducing strand count, zip/wrap combining strands around their host strand.
          if (hostCoords && merge > .001) {
            const [hx0, hy0, hz0] = rotate3D(hostCoords[p], hostCoords[p+1], hostCoords[p+2], dRx*wear, dRy*wear, spin);
            const htx = worldScaleX*hx0 + wear*bend*dx;
            const hty = spreadScale*hy0 + wear*bend*dy;
            const htz = zCenter + zScale*hz0 + wear*.00022*dz;
            const loopT = (steps + offset + direction*k) % steps * tau / steps;
            const zip = smoothstep(0, 1, merge*1.45 - .45*(.5 - .5*cos(loopT + index*.7)));
            const wrapEnv = sin(PI*zip);
            const wrapAng = 10*loopT + phase*6 + index*1.7;
            const wrapR = .026*wrapEnv;
            tx += (htx - tx)*zip + wrapR*cos(wrapAng);
            ty += (hty - ty)*zip + wrapR*sin(wrapAng)/aspect;
            tz += (htz - tz)*zip + wrapR*.85*sin(wrapAng + 1.1);
          }
        }
        // Start the longest trips first. Ease out of the current motion
        // over twelve seconds of spare time, then coast at normal speed.
        let departure = 0;
        if (goal && !fresh && !approaching) {
          const gx = (future.rings ? .49 : worldScaleX)*goal[p];
          const gy = (future.rings ? .49/aspect : worldScaleY)*goal[p+1];
          const gz = zCenter + zScale*goal[p+2] + line*.002;
          const ax = gx-position[q], ay = gy-position[q+1], az = gz-position[q+2];
          const trip = Math.sqrt(ax*ax + aspect*aspect*(ay*ay + az*az)) / driftSpeed;
          departure = Math.min(1, Math.max(0, (trip + 16 - lead)/12));
          tx += (gx-tx)*departure;
          ty += (gy-ty)*departure;
          tz += (gz-tz)*departure;
        }
        // While approaching a reduced-count strand target, add a helical coil before clamping travel.
        if (approaching && hostMergingIn) {
          const dNow = Math.hypot(tx - position[q], aspect*(ty - position[q+1]), aspect*(tz - position[q+2]));
          const coilEnv = sin(Math.min(1, dNow*4)*PI);
          const loopT = (steps + offset + direction*k) % steps * tau / steps;
          const coilAng = 8*loopT + phase*5 + index*1.4;
          tx += .022*coilEnv*cos(coilAng);
          ty += .022*coilEnv*sin(coilAng)/aspect;
          tz += .02*coilEnv*sin(coilAng + 1.2);
        }
        const vx = tx - position[q], vy = ty - position[q+1], vz = tz - position[q+2];
        const distance = Math.sqrt(vx*vx + aspect*aspect*(vy*vy + vz*vz));
        // Use the faster end of the normal range for longer journeys.
        // Ease back into the local drift over the last 1/16 of the width.
        const rate = pace[k] + (driftSpeed-pace[k])*Math.min(1, distance*16 + departure);
        // Finish on the frame crossing 30%, including fractional durations.
        const travel = approaching ? Math.min(seconds*driftSpeed,
          until > 1e-6 ? distance*seconds/(until + seconds) : distance) : seconds*rate;
        if (fresh || distance <= travel) {
          position[q] = tx;
          position[q+1] = ty;
          position[q+2] = tz;
          position[q+3] = 0;
        } else if (travel > 0) {
          const fraction = travel / distance;
          position[q] += fraction*vx;
          position[q+1] += fraction*vy;
          position[q+2] += fraction*vz;
        }
        points[k*2] = width * (.5 + position[q]);
        points[k*2+1] = height * (.5 + position[q+1]);
        depth[k] = height * position[q+2];
      }
      return {points, depth, opacity: .92 * visible};
    },
    scheduleMeasureQueues() {
      if (this._measureFrame !== null) return;
      this._measureFrame = requestAnimationFrame(() => {
        this._measureFrame = null;
        this.measureQueues();
      });
    },
    measureQueues() {
      const content = this.$refs.fieldContent?.getBoundingClientRect();
      if (content?.width && content.height) {
        // A broad radial fade leaves a faint trace of dots at the viewport edges.
        const cx = content.left + content.width / 2, cy = content.top + content.height / 2;
        const feather = Math.max(640, Math.min(900, content.width * .6));
        const nextField = {cx, cy,
          rx: Math.max(content.width / 2 + feather, Math.max(cx, window.innerWidth - cx) * 1.08),
          ry: content.height / 2 + feather};
        if (!sameGeometry(this.fieldArea, nextField)) this.fieldArea = nextField;
      }
      const bounds = this.$refs.junction?.getBoundingClientRect();
      if (!bounds?.width) return;
      // The canvas is fixed to the viewport. Follow the moving control
      // through the panel slide and page rise, including the settled frame.
      const entering = el => el?.getAnimations().some(a =>
        a.playState === 'running' && (a.animationName === 'dash-in' || a.animationName === 'rise'));
      if (entering(this.$refs.junction.closest('.dash-radio')) ||
          entering(this.$refs.junction.closest('main'))) this.scheduleMeasureQueues();
      const centers = {};
      this.$refs.directions?.querySelectorAll('.radio-direction').forEach(queue => {
        const rect = queue.getBoundingClientRect();
        centers[queue.dataset.slot] = (rect.left + rect.width / 2 - bounds.left) / bounds.width * 1000;
      });
      const centersChanged = !sameGeometry(this.queueCenters, centers);
      if (centersChanged) this.queueCenters = centers;
      if (centersChanged || this.junctionX === null) this.moveJunction();
      const playlist = this.$refs.playlist;
      const headerHeight = playlist?.querySelector('thead')?.getBoundingClientRect().height || 0;
      if (playlist) {
        const playlistRect = playlist.getBoundingClientRect();
        const boundsBottom = bounds.bottom ?? (bounds.top + bounds.height);
        const playlistBottom = playlistRect.bottom ?? bounds.top;
        const helixSpan = Math.max(1, boundsBottom - playlistBottom);
        playlist.style?.setProperty('--radio-art-extend', helixSpan + 'px');
        const historySpan = playlistRect.top != null ? bounds.top - playlistRect.top : playlistRect.height;
        const nextSpace = {
          width: bounds.width,
          historyHeight: Math.max(1, historySpan - headerHeight),
          gapHeight: bounds.height,
          helixSpan,
        };
        if (!sameGeometry(this.drawingSpace, nextSpace)) this.drawingSpace = nextSpace;
        const frame = {width: window.innerWidth, height: window.innerHeight};
        if (!sameGeometry(this.waveBounds, frame)) this.waveBounds = frame;
      }
      const button = this.$refs.tuningControl?.getBoundingClientRect();
      if (button?.width && bounds.height) {
        const nextHub = {x: button.left + button.width / 2,
          y: button.top + button.height / 2, r: button.width / 2 + 4};
        if (!sameGeometry(this.fieldHub, nextHub)) this.fieldHub = nextHub;
        const nextJunctionHub = {
          x: (button.left + button.width / 2 - bounds.left) / bounds.width * 1000,
          y: (button.top + button.height / 2 - bounds.top) / bounds.height * 112,
        };
        if (!sameGeometry(this.junctionHub, nextJunctionHub)) this.junctionHub = nextJunctionHub;
      }
      if (!this.artworkRunning) this.drawWaves();
    },
    get dialTransform() {
      const {width, historyHeight} = this.drawingSpace;
      const scale = Math.max(width / 1200, historyHeight / 340);
      return `translate(0 ${(historyHeight - 340 * scale) / 2}) scale(${scale})`;
    },
    get recordCenter() {
      const {width, historyHeight, gapHeight} = this.drawingSpace;
      const {x, y} = this.junctionHub;
      return {x: width * x / 1000, y: historyHeight + gapHeight * y / 112,
        scale: Math.max(width / 1200, Math.max(historyHeight, this.staticHistoryHeight || historyHeight) / 340)};
    },
    get engravingTransform() {
      const {x, y, scale} = this.recordCenter;
      return `translate(${x} ${y}) scale(${scale}) translate(-244 -171)`;
    },
    get recordHub() {
      const size = 119 * this.recordCenter.scale;
      return {x: this.fieldHub.x, y: this.fieldHub.y,
        radius: 1.3 * size, label: .74 * size, hole: this.fieldHub.r};
    },
    get recordEchoes() {
      const {width, height} = this.waveFrame;
      const hub = this.recordHub, phase = this.artworkPhase;
      const maxSatellites = 20;
      const swellA = .5 + .5 * sin(phase * 3.1 + this.artworkRhythms[0].offset);
      const swellB = .5 + .5 * sin(phase * 7.3 + this.artworkRhythms[1].offset);
      const surge = (swellA * swellB) ** 3;
      const drive = Math.max(0, .55 * sound.energy + .45 * sound.variation);
      const rarity = surge * (.12 + .88 * drive) + (drive ** 3) * .55;
      const count = 2.2 + 1.8 * swellA + 2.4 * drive + 14.5 * Math.min(1, rarity);
      const seed = figureSeed ?? this.artworkSeed ?? 0;
      const formation = ((seed % 4) + 4) % 4;
      const wheelTilt = (sound.wheels[0]?.angle || 0) * .25;
      const baseAngle = ((seed % 7) - 3) * .1;
      const cx = hub.x || width / 2, cy = hub.y || height / 2;
      const hubX = cx / width - .5, hubY = cy / height - .5;
      const aspect = height / width;
      const baseSize = Math.min(hub.radius || height * .14, height * .14);
      const meta = Array.from({length: maxSatellites}, (_, i) => ({
        rBase: i < 6 ? baseSize * (.31 - i * .014) : i < 14 ? baseSize * (.23 - (i - 6) * .008) : baseSize * (.17 - (i - 14) * .008),
        maxOpacity: i < 6 ? .68 - i * .025 : i < 14 ? .54 - (i - 6) * .018 : .42 - (i - 14) * .02,
      }));
      function launchGeometry(i) {
        const rBase = meta[i].rBase;
        const rx = Math.max(1, Math.min(cx, width - cx) - rBase - 14);
        const ry = Math.max(1, Math.min(cy, height - cy) - rBase - 14);
        const minClear = (hub.radius || 0) + rBase + 16;
        let dx, dy, sz, ux, uy, uz;
        if (formation === 0) {
          const ang = i < 6
            ? baseAngle + (1 - (i % 2)) * PI + Math.floor(i / 2) * tau / 3
            : i < 14
              ? -baseAngle + (i - 6) * tau / 8
              : baseAngle + (i - 14 + .5) * tau / 6;
          const ringScale = i < 6 ? .86 : i < 14 ? .64 : .94;
          const dir = i >= 6 && i < 14 ? -1 : 1;
          dx = ringScale * rx * cos(ang + wheelTilt * .4);
          dy = (ringScale - .06) * ry * sin(ang + wheelTilt * .4);
          sz = -.13 - .06 * (i % 4);
          ux = -dir * sin(ang + wheelTilt * .4);
          uy = dir * cos(ang + wheelTilt * .4);
          uz = (i % 2 ? 1 : -1) * .35;
        } else if (formation === 1) {
          const side = i % 2 ? 1 : -1;
          const k = Math.floor(i / 2);
          const arc = ((Math.ceil(k / 2) * (k % 2 ? 1 : -1)) / 5) * 1.12;
          const rad = .92 - (k % 3) * .12;
          dx = side * rad * rx * cos(arc * .65);
          dy = rad * ry * sin(arc);
          sz = -.12 - .07 * (i % 4);
          const ray = Math.atan2(dy, dx) + side * .35 + wheelTilt * .3;
          ux = cos(ray);
          uy = sin(ray);
          uz = (k % 2 ? 1 : -1) * .4;
        } else if (formation === 2) {
          const arm = (i + 1) % 2;
          const step = Math.floor(i / 2);
          const u = 1 - step / 10;
          const ang = baseAngle + arm * PI + step * .55;
          dx = (.46 + .49 * u) * rx * cos(ang);
          dy = (.46 + .49 * u) * ry * sin(ang);
          sz = -.11 - .14 * (1 - u);
          ux = -sin(ang + wheelTilt * .5);
          uy = cos(ang + wheelTilt * .5);
          uz = (arm ? 1 : -1) * .38;
        } else {
          const order = [10, 0, 3, 13, 6, 16, 1, 11, 4, 14, 7, 17, 2, 12, 5, 15, 8, 18, 9, 19];
          const s = baseAngle + order[i] * tau / 20;
          const wave = .5 + .5 * sin(2 * s + wheelTilt);
          dx = (minClear + Math.max(0, .92 * rx - minClear) * (.25 + .75 * wave)) * cos(s);
          dy = (minClear + Math.max(0, .86 * ry - minClear) * (.25 + .75 * wave)) * sin(s + .28 * sin(2 * s));
          sz = -.14 - .06 * (i % 4);
          const chord = s + PI * .38 + (i % 2 ? .2 : -.2);
          ux = cos(chord);
          uy = sin(chord);
          uz = (i % 2 ? -.32 : .32);
        }
        const dist = Math.hypot(dx, dy);
        if (dist > 0 && dist < minClear) {
          const push = minClear / dist;
          dx = Math.max(-rx, Math.min(rx, dx * push));
          dy = Math.max(-ry, Math.min(ry, dy * push));
        }
        const sx = Math.max(rBase + 8, Math.min(width - rBase - 8, cx + dx)) / width - .5;
        const sy = Math.max(rBase + 8, Math.min(height - rBase - 8, cy + dy)) / height - .5;
        const speed = .0055 + .001 * (i % 4) + .0015 * Math.max(0, sound.energy);
        const uLen = Math.hypot(ux, uy) || 1;
        return {sx, sy, sz, vx: (ux / uLen) * speed, vy: (uy / uLen) * speed / Math.max(.35, aspect), vz: uz * .009};
      }
      satellites ??= Array.from({length: maxSatellites}, (_, i) => {
        const active = count - i > .25;
        const g = launchGeometry(i);
        return {
          state: active ? 'free' : 'idle',
          x: active ? g.sx : hubX, y: active ? g.sy : hubY, z: active ? g.sz : -.05,
          vx: active ? g.vx : 0, vy: active ? g.vy : 0, vz: active ? g.vz : 0,
          spinX: 0, spinY: 0, rotation: [0, 0, 0, 1],
          presence: active ? 1 : 0,
          launchX: g.sx, launchY: g.sy, launchZ: g.sz,
          launchVx: g.vx, launchVy: g.vy, launchVz: g.vz,
          phase,
        };
      });
      return satellites.map((body, i) => {
        const {rBase, maxOpacity} = meta[i];
        const marginX = (rBase + 2) / width, marginY = (rBase + 2) / height;
        const elapsed = (phase - body.phase) * secondsPerRadian;
        if (elapsed > 0) {
          if (body.state === 'idle') {
            body.x = hubX; body.y = hubY; body.z = -.05;
          }
          const dtTotal = Math.min(30, elapsed);
          for (let left = dtTotal; left > 0; left -= .1) {
            const dt = Math.min(left, .1);
            if (body.state === 'idle') {
              if (count > i + .25) {
                const g = launchGeometry(i);
                body.state = 'projecting';
                body.x = hubX; body.y = hubY; body.z = -.05;
                body.presence = 0;
                body.vx = body.vy = body.vz = 0;
                body.spinX = body.spinY = 0;
                body.rotation = [0, 0, 0, 1];
                body.launchX = g.sx; body.launchY = g.sy; body.launchZ = g.sz;
                body.launchVx = g.vx; body.launchVy = g.vy; body.launchVz = g.vz;
              }
            } else if (body.state === 'projecting') {
              body.presence = Math.min(1, body.presence + .10 * dt);
              const proj = smoothstep(0, 1, body.presence);
              body.x = hubX + (body.launchX - hubX) * proj;
              body.y = hubY + (body.launchY - hubY) * proj;
              body.z = -.05 + (body.launchZ + .05) * proj;
              if (body.presence >= 1) {
                body.state = 'free';
                body.vx = body.launchVx;
                body.vy = body.launchVy;
                body.vz = body.launchVz;
              }
            } else {
              if (body.state === 'free' && count < i + .1) body.state = 'fading';
              else if (body.state === 'fading' && count > i + .35) body.state = 'free';
              if (body.state === 'fading') body.presence = Math.max(0, body.presence - .16 * dt);
              else body.presence = Math.min(1, body.presence + .25 * dt);
              // Pure Newtonian inertia with 3D stage-box reflections; no hidden tether.
              const speed2d = Math.hypot(body.vx, body.vy * aspect);
              if (speed2d > .014) {
                const sc = .014 / speed2d;
                body.vx *= sc; body.vy *= sc;
              }
              if (Math.abs(body.vz) > .015) body.vz = Math.sign(body.vz) * .015;
              body.x += body.vx * dt;
              body.y += body.vy * dt;
              body.z += body.vz * dt;
              const minX = marginX - .5, maxX = .5 - marginX;
              const minY = marginY - .5, maxY = .5 - marginY;
              if (body.x <= minX) { body.x = minX; body.vx = Math.abs(body.vx); }
              else if (body.x >= maxX) { body.x = maxX; body.vx = -Math.abs(body.vx); }
              if (body.y <= minY) { body.y = minY; body.vy = Math.abs(body.vy); }
              else if (body.y >= maxY) { body.y = maxY; body.vy = -Math.abs(body.vy); }
              if (body.z >= -.05) { body.z = -.05; body.vz = -Math.abs(body.vz); }
              else if (body.z <= -.50) { body.z = -.50; body.vz = Math.abs(body.vz); }
              if (body.state === 'fading' && body.presence <= 0) {
                body.state = 'idle';
                body.presence = 0;
                body.vx = body.vy = body.vz = 0;
                body.spinX = body.spinY = 0;
                body.rotation = [0, 0, 0, 1];
              }
            }
          }
          // Spin ONLY when physics collision imparted angular velocity.
          const speed = Math.hypot(body.spinX, body.spinY);
          if (speed > 0 && body.state !== 'projecting' && body.state !== 'idle') {
            const half = elapsed * speed / 2, sc = sin(half) / speed;
            const a = body.spinX * sc, b = body.spinY * sc, c = cos(half);
            const [qx, qy, qz, qw] = body.rotation;
            const rx = c*qx + a*qw + b*qz, ry = c*qy + b*qw - a*qz;
            const rz = c*qz + a*qy - b*qx, rw = c*qw - a*qx - b*qy;
            const norm = Math.hypot(rx, ry, rz, rw) || 1;
            body.rotation = [rx/norm, ry/norm, rz/norm, rw/norm];
          }
          body.phase = phase;
        }
        const p = body.presence;
        const proj = smoothstep(0, 1, p);
        const r = rBase * (body.state === 'projecting' ? .25 + .75 * proj : 1);
        return {
          state: body.state,
          x: Math.max(r + 1, Math.min(width - r - 1, width * (.5 + body.x))),
          y: Math.max(r + 1, Math.min(height - r - 1, height * (.5 + body.y))),
          z: height * Math.min(-.02, body.z),
          vx: width * body.vx, vy: height * body.vy, vz: height * body.vz,
          r, rotation: body.rotation, opacity: p * maxOpacity,
        };
      });
    },
    contactRecords(paths, radii, surfaceBands = null, surfaceClosed = 0) {
      const records = this.recordEchoes;
      const {width, height} = this.waveFrame;
      const phase = this.artworkPhase;
      flex ??= new Float32Array(14 * (steps + 1) * 2);
      const dt = Math.max(0, phase - (contactPhase ?? phase)) * secondsPerRadian;
      const decay = Math.exp(-.85 * dt);
      for (let i = 0; i < flex.length; i += 2) {
        paths[2 * i] += flex[i] *= decay;
        paths[2 * i + 1] += flex[i + 1] *= decay;
      }
      contactPhase = phase;
      resolveRecordContacts(records, this.recordHub, paths, radii, flex, steps, surfaceBands, surfaceClosed, height);
      records.forEach((disc, i) => {
        const body = satellites[i];
        if (body.state === 'projecting' || body.state === 'idle') return;
        // Turn about the tangent to the 3D impact. Unhit discs retain zero spin.
        const dx = disc.vx - body.vx * width, dy = disc.vy - body.vy * height;
        const dz = (disc.vz ?? 0) - body.vz * height;
        const impact = Math.hypot(dx, dy, dz);
        if (impact > 1e-4) {
          const kick = .35 * Math.min(1, impact / 4) / Math.max(14, disc.r, impact);
          const sx = body.spinX - dy * kick + dz * .2 * kick;
          const sy = body.spinY - dx * kick - dz * .2 * kick;
          const limit = Math.max(1, Math.hypot(sx, sy) / .36);
          body.spinX = sx / limit;
          body.spinY = sy / limit;
        }
        body.x = disc.x / width - .5;
        body.y = disc.y / height - .5;
        body.z = Math.max(-.50, Math.min(-.04, (disc.z ?? body.z * height) / height));
        body.vx = disc.vx / width;
        body.vy = disc.vy / height;
        body.vz = (disc.vz ?? 0) / height;
      });
      return records;
    },
    connectStream(slot, active) {
      activeStream = active;
      // Defer until after Alpine's effect so it only tracks the two slots.
      queueMicrotask(() => {
        if (!this.$refs?.junction?.isConnected) return;
        this.moveJunction(slot);
        if (!this.artworkRunning) this.drawWaves();
      });
    },
    moveJunction(slot = this.artworkView.connectedSlot) {
      const target = this.queueCenters[slot] ?? (slot + .5) * 1000 / this.artworkView.directionCount;
      this.junctionTarget = target;
      if (this.junctionX === null) {
        this.junctionX = target;
        return;
      }
      if (this.junctionFrame !== null || Math.abs(this.junctionX - target) < .001) return;
      let previous = performance.now();
      const frame = now => {
        // Keep momentum on a reversal, and integrate small steps after a slow frame.
        let elapsed = Math.min(64, now - previous) / 1000;
        previous = now;
        while (elapsed > 0) {
          const dt = Math.min(elapsed, 1 / 120);
          this.junctionVelocity += ((this.junctionTarget - this.junctionX) * 180
            - this.junctionVelocity * 24) * dt;
          this.junctionX += this.junctionVelocity * dt;
          elapsed -= dt;
        }
        if (Math.abs(this.junctionX - this.junctionTarget) < .02 && Math.abs(this.junctionVelocity) < .1) {
          this.junctionX = this.junctionTarget;
          this.junctionVelocity = 0;
          this.junctionFrame = null;
        } else this.junctionFrame = requestAnimationFrame(frame);
        this.drawWaves();
      };
      this.junctionFrame = requestAnimationFrame(frame);
    },
    streamHelix() {
      const {width, gapHeight, helixSpan} = this.drawingSpace;
      const {x: cx, y: cy} = this.recordHub;
      const slot = this.artworkView.connectedSlot;
      const screenX = value => cx + (value - this.junctionHub.x)*width/1000;
      const preview = activeStream !== slot && this.queueCenters[activeStream] != null;
      const span = helixSpan ?? gapHeight;
      const top = cy - gapHeight*this.junctionHub.y/112 - Math.max(0, span - gapHeight);
      return {slot, active: activeStream, x: screenX(this.junctionX),
        activeX: preview ? screenX(this.queueCenters[activeStream]) : null,
        top, height: span, unit: gapHeight};
    },
    layoutHistory(follow) {
      const scroller = this.$refs.playlist?.querySelector('.radio-track-scroll');
      const space = scroller?.querySelector('.radio-history-space');
      const history = scroller?.querySelector('.radio-history');
      if (!space || !history || !scroller.clientHeight) return;
      const headerHeight = scroller.querySelector('thead')?.getBoundingClientRect().height || 0;
      this.$refs.playlist.style.setProperty('--radio-table-head', headerHeight + 'px');
      if (this.historyCollapsed) {
        if (space.dataset.layout !== 'collapsed') {
          space.dataset.layout = 'collapsed';
          space.replaceChildren();
        }
        return;
      }
      const rowHeight = history.querySelector('tr')?.getBoundingClientRect().height || 48;
      const height = Math.max(0, scroller.clientHeight - headerHeight - history.getBoundingClientRect().height);
      const layoutKey = [scroller.clientWidth, scroller.clientHeight, height, rowHeight, history.rows.length].join(':');
      if (space.dataset.layout === layoutKey) return;
      space.dataset.layout = layoutKey;
      const count = Math.ceil(height / rowHeight);
      const columns = scroller.querySelector('thead tr')?.children.length || 10;
      space.replaceChildren(...Array.from({length: count}, (_, index) => {
        const row = document.createElement('tr');
        row.className = 'radio-empty-row';
        // Keep the grid aligned with played tracks. Only the top row can be partial.
        row.style.height = (index ? rowHeight : height - (count - 1) * rowHeight) + 'px';
        row.insertCell().colSpan = columns;
        return row;
      }));
      // Open at the newest play. Follow additions only if the listener was there.
      if (follow !== false)
        scroller.scrollTo({top: scroller.scrollHeight, behavior: follow ? 'smooth' : 'instant'});
    },
    fitSpace() {
      const content = this.$refs.fieldContent;
      if (!this.artworkView.visible || !content?.isConnected) return;
      const main = content.closest('main');
      const bottomPadding = main ? parseFloat(getComputedStyle(main).paddingBottom) : 20;
      const session = this.$refs.session;
      if (session?.getClientRects().length) {
        const top = session.getBoundingClientRect().top + window.scrollY;
        const height = Math.max(0, window.innerHeight - top - bottomPadding);
        session.style.setProperty('--radio-session-height', height + 'px');
        const junction = this.$refs.junction.getBoundingClientRect().height;
        const expanded = Math.max(0, Math.min(height * .52, height - junction - 120,
          Math.max(140, window.innerHeight * .5 - top - 16)));
        this.staticHistoryHeight = expanded;
        session.style.setProperty('--radio-history-height', expanded + 'px');
        if (this.historyCollapsed) {
          const playlist = this.$refs.playlist;
          const headH = playlist?.querySelector('.radio-track-scroll thead')?.getBoundingClientRect().height || 0;
          const singleRow = playlist?.querySelector('.radio-history > tr.radio-playing') ||
            playlist?.querySelector('.radio-history > tr:last-child');
          const rowH = singleRow?.getBoundingClientRect().height || 0;
          const collapsed = Math.min(expanded, Math.ceil(headH + rowH + 14));
          session.style.setProperty('--radio-playlist-collapsed-height', collapsed + 'px');
        } else {
          session.style.removeProperty('--radio-playlist-collapsed-height');
        }
      }
      this.layoutHistory();
      this.measureQueues();
    },
    animateQueues(slots) {
      if (!slots.length) return;
      this.$nextTick(() => {
        for (const slot of slots) {
          const card = this.$refs.directions?.querySelector(`[data-slot="${slot}"]`);
          for (const element of card?.querySelectorAll('.radio-queue-art, .radio-direction-tracks') || [])
            element.animate([{opacity: .15, filter: 'blur(4px)', transform: 'translateY(8px)'},
              {opacity: 1, filter: 'blur(0)', transform: 'translateY(0)'}], {duration: 650, easing: 'cubic-bezier(.2,.8,.2,1)'});
        }
      });
    },
  };
}

// Resolve solid 3D contacts across discs, strands, shapes, and active mesh surfaces.
function resolveRecordContacts(records, hub, paths, radii, flex, steps, surfaceBands = null, surfaceClosed = 0, viewHeight = 1000) {
  const stride = 4 * (steps + 1);
  // Project the 3D tilted vinyl and its thin edge onto the 3D contact normal (nx, ny, nz).
  function contactRadius(disc, nx, ny, nz = 0) {
    const [x, y, z, w] = disc.rotation;
    const ax = 2 * (x * z + w * y);
    const ay = -2 * (y * z - w * x);
    const az = 1 - 2 * (x * x + y * y);
    const dot = ax * nx + ay * ny + az * nz;
    return disc.r * (Math.sqrt(Math.max(0, 1 - dot * dot)) + .018 * Math.abs(dot));
  }
  // Displace the contact segment and taper the bend by arc length on both
  // sides. The same strand can cross this spot again elsewhere in the loop.
  function bend(start, k, dx, dy, radius) {
    for (const direction of [-1, 1]) {
      let j = start + 4 * ((direction < 0 ? k : k + 1) % steps);
      let arc = 0;
      for (let n = 0; n < steps / 2 && arc < 3 * radius; ++n) {
        const weight = .5 + .5 * Math.cos(Math.PI * arc / (3 * radius));
        const next = start + (j - start + direction * 4 + steps * 4) % (steps * 4);
        arc += Math.hypot(paths[next] - paths[j], paths[next + 1] - paths[j + 1]);
        paths[j] += dx * weight;
        paths[j + 1] += dy * weight;
        flex[j / 2] += dx * weight;
        flex[j / 2 + 1] += dy * weight;
        j = next;
      }
    }
    paths[start + 4 * steps] = paths[start];
    paths[start + 4 * steps + 1] = paths[start + 1];
    flex[start / 2 + 2 * steps] = flex[start / 2];
    flex[start / 2 + 2 * steps + 1] = flex[start / 2 + 1];
  }
  // Test if (px, py) lies inside 2D triangle (ax,ay)-(bx,by)-(cx,cy), returning barycentric coords.
  function barycentric(px, py, ax, ay, bx, by, cx, cy) {
    const v0x = cx - ax, v0y = cy - ay;
    const v1x = bx - ax, v1y = by - ay;
    const v2x = px - ax, v2y = py - ay;
    const dot00 = v0x * v0x + v0y * v0y, dot01 = v0x * v1x + v0y * v1y;
    const dot02 = v0x * v2x + v0y * v2y, dot11 = v1x * v1x + v1y * v1y;
    const dot12 = v1x * v2x + v1y * v2y;
    const denom = dot00 * dot11 - dot01 * dot01;
    if (Math.abs(denom) < 1e-6) return null;
    const inv = 1 / denom;
    const u = (dot11 * dot02 - dot01 * dot12) * inv;
    const v = (dot00 * dot12 - dot01 * dot02) * inv;
    return u >= 0 && v >= 0 && u + v <= 1 ? [1 - u - v, v, u] : null;
  }
  const rowBounds = Array.from({length: radii.length}, () => [Infinity, -Infinity, Infinity, -Infinity, Infinity, -Infinity]);
  function updateBounds(row) {
    const b = rowBounds[row], start = row * stride;
    let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity, z0 = Infinity, z1 = -Infinity;
    for (let k = 0, j = start; k <= steps; k++, j += 4) {
      const x = paths[j], y = paths[j + 1], z = paths[j + 2];
      if (x < x0) x0 = x; if (x > x1) x1 = x;
      if (y < y0) y0 = y; if (y > y1) y1 = y;
      if (z < z0) z0 = z; if (z > z1) z1 = z;
    }
    b[0] = x0; b[1] = x1; b[2] = y0; b[3] = y1; b[4] = z0; b[5] = z1;
  }
  const maxMeshSpan = .55 * viewHeight;
  for (let pass = 0; pass < 5; ++pass) {
    const compliance = pass === 0 ? .78 : pass === 1 ? .5 : 1;
    let touched = false;
    for (let row = 0; row < radii.length; ++row) updateBounds(row);
    for (let i = 0; i < records.length; ++i) {
      const disc = records[i];
      if (disc.opacity < .005 || disc.state === 'projecting' || disc.state === 'idle') continue;
      for (let h = -1; h < i; ++h) {
        const other = h < 0 ? hub : records[h];
        if (other.opacity < .005 || (h >= 0 && (other.state === 'projecting' || other.state === 'idle'))) continue;
        const discZ = disc.z ?? 0;
        const otherZ = h < 0 ? 0 : (other.z ?? 0);
        const dx = disc.x - other.x, dy = disc.y - other.y;
        const dz = h < 0 ? 0 : discZ - otherZ;
        if (h < 0 && discZ < -hub.radius * 1.4) continue;
        const distance = Math.hypot(dx, dy, dz);
        const nx = distance ? dx / distance : 1, ny = distance ? dy / distance : 0, nz = distance ? dz / distance : 0;
        const overlap = contactRadius(disc, nx, ny, nz) + (h < 0 ? hub.radius : contactRadius(other, nx, ny, nz)) - distance;
        if (overlap <= .001) continue;
        touched = true;
        const share = h < 0 ? 1 : other.r ** 2 / (disc.r ** 2 + other.r ** 2);
        const speed = (disc.vx - (other.vx ?? 0)) * nx + (disc.vy - (other.vy ?? 0)) * ny + ((disc.vz ?? 0) - (other.vz ?? 0)) * nz;
        const impulse = -1.65 * Math.min(speed, 0);
        disc.x += nx * overlap * share;
        disc.y += ny * overlap * share;
        disc.vx += nx * impulse * share;
        disc.vy += ny * impulse * share;
        if (h >= 0) {
          disc.z = discZ + nz * overlap * share;
          disc.vz = (disc.vz ?? 0) + nz * impulse * share;
          other.x -= nx * overlap * (1 - share);
          other.y -= ny * overlap * (1 - share);
          other.z = otherZ - nz * overlap * (1 - share);
          other.vx -= nx * impulse * (1 - share);
          other.vy -= ny * impulse * (1 - share);
          other.vz = (other.vz ?? 0) - nz * impulse * (1 - share);
        }
      }
      for (let row = 0; row < radii.length; ++row) {
        if (!radii[row]) continue;
        const clearance = disc.r + radii[row], start = row * stride;
        const rb = rowBounds[row];
        const discZ = disc.z ?? 0;
        if (disc.x < rb[0] - clearance || disc.x > rb[1] + clearance ||
            disc.y < rb[2] - clearance || disc.y > rb[3] + clearance ||
            discZ < rb[4] - clearance || discZ > rb[5] + clearance) continue;
        let rowBent = false;
        for (let k = 0, j = start; k < steps; ++k, j += 4) {
          const x = paths[j], y = paths[j + 1], z = paths[j + 2];
          const endX = paths[j + 4], endY = paths[j + 5], endZ = paths[j + 6];
          if (disc.x < Math.min(x, endX) - clearance || disc.x > Math.max(x, endX) + clearance ||
              disc.y < Math.min(y, endY) - clearance || disc.y > Math.max(y, endY) + clearance ||
              discZ < Math.min(z, endZ) - clearance || discZ > Math.max(z, endZ) + clearance) continue;
          const dx = endX - x, dy = endY - y, dz = endZ - z, length2 = dx * dx + dy * dy + dz * dz;
          if (!length2) continue;
          const t = Math.max(0, Math.min(1, ((disc.x - x) * dx + (disc.y - y) * dy + (discZ - z) * dz) / length2));
          const rx = disc.x - x - t * dx, ry = disc.y - y - t * dy, rz = discZ - z - t * dz;
          const distance = Math.hypot(rx, ry, rz);
          let nx, ny, nz;
          if (distance > 1e-6) {
            nx = rx / distance; ny = ry / distance; nz = rz / distance;
          } else {
            const pLen = Math.hypot(dx, dy) || 1;
            nx = -dy / pLen; ny = dx / pLen; nz = 0;
          }
          const overlap = contactRadius(disc, nx, ny, nz) + radii[row] - distance;
          if (overlap <= .001) continue;
          touched = rowBent = true;
          const dvz = disc.vz ?? 0;
          const speed = disc.vx * nx + disc.vy * ny + dvz * nz;
          const impulse = -1.65 * Math.min(speed, 0);
          disc.vx += impulse * nx;
          disc.vy += impulse * ny;
          disc.vz = dvz + impulse * nz;
          const give = overlap * compliance;
          disc.x += nx * (overlap - give);
          disc.y += ny * (overlap - give);
          disc.z = (disc.z ?? 0) + nz * (overlap - give);
          bend(start, k, -nx * give, -ny * give, clearance / (1 + pass ** 3));
        }
        if (rowBent) updateBounds(row);
      }
      // Solid 3D mesh surface collision: prevent satellites from passing through active mesh quads.
      if (surfaceBands && radii.length > 1) {
        const dzClear = Math.max(8, disc.r * .45);
        const dz = disc.z ?? 0;
        for (let b = 0; b < radii.length; ++b) {
          if ((surfaceBands[b] ?? 0) < .15 || (b === radii.length - 1 && surfaceClosed < .5)) continue;
          const rowA = b, rowB = (b + 1) % radii.length;
          const ba = rowBounds[rowA], bb = rowBounds[rowB];
          if (disc.x < Math.min(ba[0], bb[0]) - disc.r || disc.x > Math.max(ba[1], bb[1]) + disc.r ||
              disc.y < Math.min(ba[2], bb[2]) - disc.r || disc.y > Math.max(ba[3], bb[3]) + disc.r ||
              dz < Math.min(ba[4], bb[4]) - dzClear || dz > Math.max(ba[5], bb[5]) + dzClear) continue;
          const startA = rowA * stride, startB = rowB * stride;
          let meshBent = false;
          for (let k = 0; k < steps; ++k) {
            const iA0 = startA + 4 * k, iA1 = iA0 + 4, iB0 = startB + 4 * k, iB1 = iB0 + 4;
            const ax0 = paths[iA0], ay0 = paths[iA0 + 1], az0 = paths[iA0 + 2];
            const ax1 = paths[iA1], ay1 = paths[iA1 + 1], az1 = paths[iA1 + 2];
            const bx0 = paths[iB0], by0 = paths[iB0 + 1], bz0 = paths[iB0 + 2];
            const bx1 = paths[iB1], by1 = paths[iB1 + 1], bz1 = paths[iB1 + 2];
            if (Math.hypot(bx0 - ax0, by0 - ay0) > maxMeshSpan) continue;
            if (disc.x < Math.min(ax0, ax1, bx0, bx1) - disc.r || disc.x > Math.max(ax0, ax1, bx0, bx1) + disc.r ||
                disc.y < Math.min(ay0, ay1, by0, by1) - disc.r || disc.y > Math.max(ay0, ay1, by0, by1) + disc.r ||
                dz < Math.min(az0, az1, bz0, bz1) - dzClear || dz > Math.max(az0, az1, bz0, bz1) + dzClear) continue;
            let tri = barycentric(disc.x, disc.y, ax0, ay0, ax1, ay1, bx1, by1);
            let t1x = ax0, t1y = ay0, t1z = az0, t2x = ax1, t2y = ay1, t2z = az1, t3x = bx1, t3y = by1, t3z = bz1;
            if (!tri) {
              tri = barycentric(disc.x, disc.y, ax0, ay0, bx1, by1, bx0, by0);
              if (!tri) continue;
              t2x = bx1; t2y = by1; t2z = bz1;
              t3x = bx0; t3y = by0; t3z = bz0;
            }
            const surfZ = tri[0] * t1z + tri[1] * t2z + tri[2] * t3z;
            const diffZ = dz - surfZ;
            const gapZ = Math.abs(diffZ);
            if (gapZ >= dzClear) continue;
            const e1x = t2x - t1x, e1y = t2y - t1y, e1z = t2z - t1z;
            const e2x = t3x - t1x, e2y = t3y - t1y, e2z = t3z - t1z;
            let nx = e1y * e2z - e1z * e2y;
            let ny = e1z * e2x - e1x * e2z;
            let nz = e1x * e2y - e1y * e2x;
            const nLen = Math.hypot(nx, ny, nz);
            if (nLen < 1e-4) continue;
            nx /= nLen; ny /= nLen; nz /= nLen;
            const side = diffZ >= 0 ? (nz >= 0 ? 1 : -1) : (nz <= 0 ? 1 : -1);
            nx *= side; ny *= side; nz *= side;
            const overlap = dzClear - gapZ;
            touched = meshBent = true;
            const dvz = disc.vz ?? 0;
            const vDotN = disc.vx * nx + disc.vy * ny + dvz * nz;
            const impulse = -1.65 * Math.min(vDotN, 0);
            disc.vx += impulse * nx;
            disc.vy += impulse * ny;
            disc.vz = dvz + impulse * nz;
            const give = overlap * compliance * .35;
            disc.x += nx * (overlap - give);
            disc.y += ny * (overlap - give);
            disc.z = dz + nz * (overlap - give);
            bend(startA, k, -nx * give * .5, -ny * give * .5, disc.r);
            bend(startB, k, -nx * give * .5, -ny * give * .5, disc.r);
            break;
          }
          if (meshBent) {
            updateBounds(rowA);
            updateBounds(rowB);
          }
        }
      }
    }
    if (!touched) break;
  }
}
