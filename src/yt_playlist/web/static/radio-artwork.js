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
  function hearLevels(id, packets) {
    for (const packet of packets) {
      if (!id || packet.recording_id !== id) continue;
      if (recording !== id || play !== packet.play_id) clearSound();
      recording = id;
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
  // Closed contours with matching sample counts can change topology without
  // changing meshes. Bake the static coordinates once, in normalized space.
  // Each function returns a different construction for the fourteen traces.
  const figures = [
    // Concentric circles. Keep the same depth around each circumference.
    (t, i, f, n, a) => {
      const r = .39 + .61*f + .033*sin(a + n*f);
      return [r*cos(t+a), r*sin(t+a), .4*sin(a + 4*f)];
    },
    // A single rolling circle traces evenly spaced loops around a clear core.
    (t, i, f, n, a) => {
      const b = t+a, loop = a-(n+4)*t, r = .7+.14*f, pen = .115+.165*f;
      return [r*cos(b)+pen*cos(loop), r*sin(b)+pen*sin(loop), sin((n+5)*t)];
    },
    // Trace all fourteen spokes in order on each loop. Sending an entire
    // previous loop to one spoke pulled half its points across the screen.
    (t, i, f, n, a) => {
      const r = .68 + .63*cos(14*t), b = a + t + .16*f + .36*r - .061*sin(14*t);
      return [r*cos(b), r*sin(b), sin(t+a)];
    },
    // Great circles of a globe, turned about a common tilted axis.
    (t, i, f, n, a) => {
      const b = f*PI*.9, x = cos(t)*cos(b), y = sin(t), tilt = a + .25;
      return [1.04*(x*cos(tilt) - y*sin(tilt)), x*sin(tilt) + y*cos(tilt), cos(t)*sin(b)];
    },
    // Three arms spiral out and back while circling the origin once.
    (t, i, f, n, a) => {
      const r = .65 + .49*cos(3*t), b = a + t + (r-.65)*2.7 + f*1.7;
      return [r*cos(b), r*sin(b), sin(b + t)];
    },
    // Interlocking triangles with alternating overpasses at the three corners.
    (t, i, f, n, a) => {
      const side = t*3/tau, j = Math.floor(side), p = side - j;
      const b = a + j*tau/3 + (i%3)*tau/9 + .22*f;
      const r = .74 + .56*f;
      return [r*((1-p)*cos(b) + p*cos(b+tau/3)), r*((1-p)*sin(b) + p*sin(b+tau/3)),
        sin(t*3 + i*tau/3)];
    },
    // A flower with a second whorl of smaller petals.
    (t, i, f, n, a) => {
      const b = t + a + .38*f, r = .64 + .42*cos(n*t) + .1*cos(2*n*t + f*4);
      return [r*cos(b), r*sin(b), sin(n*t + f*4)];
    },
    // Woven superellipses turning from diamonds into squares.
    (t, i, f, n, a) => {
      const power = .82 + 4*f, x = cos(t), y = sin(t);
      const r = (Math.abs(x)**power + Math.abs(y)**power)**(-1/power);
      const b = t + a + .7*f;
      return [r*cos(b), r*sin(b), sin(4*t + f*4)];
    },
    // Interleaved strands around a torus with a hollow core.
    (t, i, f, n, a) => {
      const b = t + a, twist = (n | 1)*t + tau*i/14, r = .76 + .34*cos(twist);
      return [r*cos(b), r*sin(b), sin(twist)];
    },
    // Subdivide alternating scales of a star into smaller teeth.
    (t, i, f, n, a) => {
      const b = t + a + .16*f;
      let r = .53 + .42*f;
      for (let k = 1; k <= 16; k *= 4)
        r += .21*Math.asin(cos(t*n*k))/k;
      return [r*cos(b), r*sin(b), cos(n*t + 3*f)];
    },
    // Parallel pleats along a closed band, with a common fold axis.
    (t, i, f, n, a) => {
      const x = 1.04*cos(t), fold = n*x+a;
      return [x, (.17+.55*f)*sin(t) + .27*sin(fold), cos(fold)];
    },
    // Nautilus. Successive ridges flare out from a logarithmic spiral.
    (t, i, f, n, a) => {
      const u = (1-cos(t))/2, b = a + 4.7*PI*u + .19*sin(t);
      const r = Math.exp(2.34*(u-1))*(.68+.6*f);
      return [r*cos(b), r*sin(b), sin(PI*f)*(.5+u)+.23*sin(t)];
    },
    // Coil two scaled serpents around a torus. Each contour runs down
    // one flank and returns along the other, tapering at the tail.
    (t, i, f, n, a) => {
      const u = (1-cos(t))/2, b = a+tau*u+(i%2)*PI, twist = (n-1)*b+(i%2)*PI;
      const head = Math.exp(-(((u-.95)*28)**2));
      const flank = (1+Math.floor(i/2))*.022*sin(t)*(1+.14*cos(42*b)+1.9*head);
      const r = .74+.24*cos(twist)+flank;
      return [r*cos(b), r*sin(b), .78*sin(twist)+.19*cos(flank*9)+.28*head];
    },
    // Delta or tree. Root-to-tip paths share their first branches,
    // splitting in three dimensions at successively smaller scales.
    (t, i, f, n, a) => {
      const u = 2.5*(1-cos(t));
      let x = .045*sin(t), y = 1, z = 0, b = .18*sin(a);
      for (let j = 0; j < 5 && j < u; ++j) {
        const length = .62*.81**j * Math.min(1,u-j);
        if (j) b += (((i+1) >> (4-j)) & 1 ? 1 : -1)*(.78-.058*j);
        x += length*sin(b);
        y -= length*cos(b);
        z += length*sin(b*j+a);
      }
      return [.86*x + .04*sin(4*u+a), 1.13*y-.12, z];
    },
    // Aloe blades peel away from a raised center in a pinwheel.
    (t, i, f, n, a) => {
      const u = (1-cos(t))*.5, b = a+i*tau/14 + u*(.65+.13*n) + .21*sin(t);
      const r = .14 + u*(.8+.21*(i%2));
      return [r*cos(b), r*sin(b), .75*cos(PI*u)+.3*sin(t)];
    },
    // Each fern pinna has smaller leaflets along its two edges.
    (t, i, f, n, a) => {
      const j = Math.floor(i/2), side = i%2 ? 1 : -1, u = (1-cos(t))/2;
      const x = -.94+.239*j + (.3+.04*j)*u;
      const y = .17*sin(3*x+a) + side*((1-.105*j)*u + .15*sin(t)*(.72+.28*cos(32*t)));
      return [x, y, .68*sin(3*x+a)+.35*side*sin(t)];
    },
    // Romanesco. Smaller knuckles sit on each ridge of a tapering cone.
    (t, i, f, n, a) => {
      const b = t+a+f*1.35, crown = .15*cos(8*t)+.052*cos(32*t)+.016*cos(96*t);
      const r = (.14+.84*f)*(1+crown);
      return [r*cos(b), .78*r*sin(b)+.68*(f-.5), 1.15-2*f+.65*r*sin(b)+crown];
    },
    // A sixfold ice crystal, with two smaller forks on every main arm.
    (t, i, f, n, a) => {
      const b = t+a+.02*sin(PI*f), arm = Math.abs(sin(3*t));
      const r = (.39+.8*f)*(1-.73*arm**.55+.12*cos(36*t)+.045*cos(108*t));
      return [r*cos(b), r*sin(b), .75*cos(6*t)*sin(f*PI)+.22*cos(36*t)];
    },
    // Paired veins along a saddle-shaped leaf with a serrated margin.
    (t, i, f, n, a) => {
      const side = i%2 ? 1 : -1, base = -.96+.24*Math.floor(i/2);
      const u = (1-cos(t))/2, x = base + .48*u + .105*sin(t);
      const y = side*u*Math.sqrt(1-x*x)*(.88+.052*cos(22*t));
      return [x, y+.14*sin(3*x+a), .65*cos(3*x+a)-.65*y*y+.21*sin(t)];
    },
    // A broad river braiding through a shallow valley.
    (t, i, f, n, a) => {
      const x = 1.09*cos(t), bank = sin(t)*(.09+.34*f);
      const bend = 3*x + a + .54*sin(n*x);
      return [x, .55*sin(bend) + bank, .64*cos(bend)+.32*sin(t+f*PI)];
    },
    // Scalloped mandala with a raised inner crown and alternating relief.
    (t, i, f, n, a) => {
      const petal = (n+6)*t, b = t+a;
      const r = .32+.68*f + (.11+.065*f)*cos(petal) + .028*cos(3*petal+f*tau);
      return [r*cos(b), r*sin(b), .6*sin(petal)+.42*cos(3*PI*f)];
    },
    // Twin fiddleheads. Each frond curls back inward, lifting at its tip.
    (t, i, f, n, a) => {
      const side = i%2 ? 1 : -1, u = (1-cos(t))/2;
      const b = (.3+.5*sin(a)) + 3.8*PI*u;
      const r = (.59+.025*Math.floor(i/2))*(1-.91*u)+.012*sin(t);
      return [side*(.48-r*cos(b)), side*(.15+r*sin(b)), side*(u-.5)+.39*sin(b)];
    },
    // Opposing spirals on a domed sunflower seed head.
    (t, i, f, n, a) => {
      const u = (1-cos(t))/2, side = i%2 ? 1 : -1;
      const b = a + Math.floor(i/2)*tau/7 + side*(u*4.8+.14*sin(t));
      const r = .115+.95*u;
      return [r*cos(b), r*sin(b), .85-r*r+.09*cos(34*t)];
    },
    // A horned dragon in profile. The crest, cheek, eye and swept horns
    // stand proud of the neck. Keep the face near an exposed outer edge.
    (t, i, f, n, a) => {
      const side = cos(a) < 0 ? -1 : 1;
      const u = (1-cos(t))/2;
      if (i === 6) return [side*(.818+.029*cos(t)), .033+.042*sin(t), 1.24+.1*cos(t)];
      if (i === 5 || i === 7) {
        const high = i === 5;
        return [side*(.81-.29*u+.025*sin(t)), .01-(high ? .32 : .18)*u*u+.036*sin(t),
          (high ? .72 : 1.05)-.34*u];
      }
      if (i === 4 || i === 8) {
        const jaw = i === 8;
        return [side*(.64+.39*u), .08-.08*sin(PI*u)+(jaw ? .096 : .025)+
          (jaw ? .036 : .10)*sin(t)*(1.5-u), .86+.22*sin(t)];
      }
      const turns = (1-u)*(n+8)*.79;
      const x = -1.08+1.81*u, y = -.31*cos(turns)+.36*sin(turns*1.7)+.4*u**9;
      const spines = Math.max(0, -sin(t)) * Math.max(0,cos(46*t))**4;
      const girth = (.085+.15*u)*(.15+.85*Math.abs(2*f-1));
      return [side*(x+.09*sin(t)*cos(turns)), y+girth*(sin(t)-.54*spines),
        .66*cos(turns)+.32*cos(PI*f)];
    },
  ];
  function shapeParams(seed) {
    const random = generator(seed ^ 0xA511E9B3);
    const family = seed % figures.length, trace = figures[family];
    const n = 4 + Math.floor(random()*5), a = random()*tau;
    return {random, family, trace, n, a};
  }
  function makeFigure(seed, origin, alignment = []) {
    const {random, family, trace, n, a} = shapeParams(seed);
    // Local oscillators overlap in the plane of the seed. Bake their
    // influence once so nearby points travel together, even on other lines.
    const fields = Array.from({length: 3 + Math.floor(random()*3)}, (_, j) => {
      const heading = a + tau*j/4 + random()*.7;
      return {x: .78*cos(heading), y: .78*sin(heading), width: .38 + random()*.42,
        rate: 4 + random()*6, offset: random()*tau, dx: 0, dy: 0};
    });
    const lines = Array.from({length: 14}, (_, i) => {
      const path = Array.from({length: steps}, (_, k) => trace(k*tau/steps, i, i/13, n, a));
      // A closed curve has no privileged first point. Line up the seam and
      // winding with the current mesh to avoid turning a loop inside out.
      alignment[i] ??= origin ? alignLoop(origin[i], path).order : [0, 1];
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
    return {lines, fields, alignment, rings: family === 0, angle: a};
  }
  function alignLoop(source, path, aspect = 1, rings = false) {
    let best = Infinity, order, longest;
    const sx = rings ? .49 : .51, sy = rings ? .49 : .64*.79*aspect;
    const stride = steps/path.length;
    for (const direction of [1, -1]) {
      for (let offset = 0; offset < steps; offset += 8) {
        let sum = 0, peak = 0;
        for (let k = 0; k < steps; k += 8) {
          const [x,y,z] = path[((steps + offset + direction*k) % steps)/stride];
          const d = (source[4*k] - sx*x)**2 + (aspect*source[4*k+1] - sy*y)**2 +
            (aspect*(source[4*k+2] + .145 - .068*z))**2;
          sum += d;
          peak = Math.max(peak,d);
        }
        // Give the longest journey more weight than the mean. One late
        // vertex can leave a spike in an otherwise finished outline.
        const cost = peak + .25*sum*8/steps;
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
    const groups = [0, 1, 2, 3, 4, 5, 2, 5, 1, 2, 6, 4, 1, 7, 4, 7, 2, 2, 7, 6, 2, 4, 4, 1];
    const last = groups[figureSeed % figures.length];
    const choices = figures.map((_, i) => i).filter(i => groups[i] !== last);
    const family = choices[Math.floor(random() * choices.length)];
    return Math.floor(random()*0x1000000) * figures.length + family;
  }
  function prepareFigure(plan, aspect, seconds) {
    const origin = figure.lines.map(line => line.position);
    if (!plan.alignment) {
      // With a short lead (e.g. an interlude), try a few other silhouettes
      // if this one needs impossibly long journeys. Only bake one mesh.
      const random = generator(plan.seed);
      const budget = (driftSpeed * Math.max(0, seconds-8))**2;
      let best = Infinity;
      for (let trial = 0; trial < 6 && best > budget; trial++) {
        const seed = trial ? nextSeed(random) : plan.seed;
        const {family, trace, n, a} = shapeParams(seed);
        let peak = 0;
        const alignment = [];
        for (let i = 0; i < 14 && peak < best; i++) {
          const path = Array.from({length: 64}, (_, k) => trace(k*tau/64, i, i/13, n, a));
          const {order, longest} = alignLoop(origin[i], path, aspect, family === 0);
          alignment.push(order);
          peak = Math.max(peak, longest);
        }
        if (peak < best) {
          best = peak;
          plan.seed = seed;
          plan.alignment = alignment;
        }
      }
    }
    plan.shape = makeFigure(plan.seed, origin, plan.alignment);
  }
  function changeFigure(view, model) {
    const {recordingId: id, timeline} = view;
    if (id == null) return;
    const now = model.artworkPhase * secondsPerRadian;
    if (figureTrack != null && id !== figureTrack) {
      const plan = upcoming?.id === id ? upcoming : null;
      const origin = figure.lines.map((line, i) => {
        if (!line.position) model.waveLine(i);
        return line.position;
      });
      figureSeed = plan?.seed ?? nextSeed();
      figure = plan?.shape ?? makeFigure(figureSeed, origin, plan?.alignment);
      figure.arrival = plan?.arrival ?? now;
      figure.lines.forEach((line, i) => {
        line.position = origin[i];
        line.phase = model.artworkPhase;
        for (let j = 3; j < line.position.length; j += 4) line.position[j] = 1;
      });
      upcoming = null;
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
    if (upcoming?.id !== nextId) upcoming = {id: nextId, seed: nextSeed()};
    upcoming.arrival = start + duration + .3*nextDuration;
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
        if (view.playlistId) hearLevels(view.recordingId, event.detail);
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
      const {playlistId, recordingId} = view;
      if (recording && recording !== recordingId) clearSound();
      if (playlistId !== this.artworkPlaylistId) {
        clearSound();
        sound = neutral();
      }
      if (!playlistId) {
        if (this.artworkPlaylistId) {
          this.pauseArtworkMotion();
          this.artworkPlaylistId = null;
          this.artworkPhase = 0;
          figure = upcoming = satellites = null;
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
      figure = makeFigure(figureSeed, null, restore ? saved.alignment : undefined);
      if (restore) {
        figure.lines.forEach((line, i) => {
          line.position = new Float64Array(saved.positions[i]);
          line.phase = this.artworkPhase;
          line.aspect = saved.aspect;
        });
      }
      figure.arrival = restore ? saved.arrival : undefined;
      upcoming = restore ? saved.upcoming : null;
      satellites = restore ? saved.satellites : null;
      flex = contactPhase = null;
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
          families: figures.length,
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
        (paths, radii) => this.contactRecords(paths, radii));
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
      const widths = Array.from({length:14}, (_, i) => {
        const weight = Math.max(0, Math.min(1, 1.5*cos(shift + i*tau*4/14)));
        return weight*weight*(3-2*weight)*open*open*(3-2*open);
      });
      // Each corner follows a different eased wheel from the five-second
      // sample. Aim in viewport coordinates, then set cone cosine and power.
      const beams = [0, 1].map(side => {
        const angle = (sound.wheels[2+side]?.angle || 0) + phase*(side ? -2 : 2);
        return [(side ? .77 : .23) + .055*sin(angle), -.51 + .067*cos(angle),
          .905 + .021*sin(angle+.7) + .01*sound.variation, 1.95 + .36*sound.energy + .24*cos(angle)];
      });
      const warp = [phase*2 + (sound.wheels[0]?.angle || 0),
        phase*3 + (sound.wheels[1]?.angle || 0), .13 + .045*sound.energy, .09 + .06*sound.variation];
      return {hue: sound.hue, beams, warp, strength: 1 + .15 * sound.energy + .1 * sound.variation,
        widths, braid: accent === 1, facet: accent === 2};
    },
    waveLine(index, points = new Float32Array((steps + 1) * 2), depth = new Float32Array(steps + 1)) {
      const line = index - 6.5;
      const visible = Math.max(0, Math.min(1, 7.5 - Math.abs(line) - sound.fade / 2));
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
      // Bend the same part of the seed on neighboring traces even when
      // their seams and winding were reordered for a shorter journey.
      const wheels = sound.wheels.map(({angle, radius, fan}, i) => {
        const frequency = tau * [3, -7, 17, -41][i] / steps;
        const start = angle + line*fan + phase*(i+1)*(rings ? 3 : .45) + frequency*offset;
        const step = frequency*direction;
        return {x: radius * cos(start), y: radius * sin(start), cos: cos(step), sin: sin(step)};
      });
      const spacing = 1 + line * (.007 + .005 * sound.energy + .003 * sound.variation);
      const spread = sound.spread * .64 * spacing;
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
        let tx, ty, tz = -.145 + .068*z + line*.0015;
        if (approaching || fresh) {
          tx = (rings ? .49 : .51)*x;
          ty = (rings ? .49/aspect : .64*.79)*y;
        } else {
          // Let arcs peel away and wind back through the other rings. The
          // seed itself is circular; local bends start only after arrival.
          // Concentrate erosion near the seeded fields. Long arcs and
          // straight edges outside them retain the original construction.
          const wear = .12 + .88*(pace[k]-slowDrift)/(driftSpeed-slowDrift);
          tx = (rings ? radius*x : .51*spacing*(x*c - y*s)) + wear*bend*dx;
          ty = (rings ? radius*y/aspect : spread*(x*s + y*c)) + wear*bend*dy;
          tz += wear*.00013*dz;
          for (let j = 0; j < fields.length; j++) {
            const weight = weights[k*fields.length+j];
            tx += weight*fields[j].dx;
            ty += weight*fields[j].dy;
          }
        }
        // Start the longest trips first. Ease out of the current motion
        // over twelve seconds of spare time, then coast at normal speed.
        let departure = 0;
        if (goal && !fresh && !approaching) {
          const gx = (future.rings ? .49 : .51)*goal[p];
          const gy = (future.rings ? .49/aspect : .64*.79)*goal[p+1];
          const gz = -.145 + .068*goal[p+2] + line*.0015;
          const ax = gx-position[q], ay = gy-position[q+1], az = gz-position[q+2];
          const trip = Math.sqrt(ax*ax + aspect*aspect*(ay*ay + az*az)) / driftSpeed;
          departure = Math.min(1, Math.max(0, (trip + 16 - lead)/12));
          tx += (gx-tx)*departure;
          ty += (gy-ty)*departure;
          tz += (gz-tz)*departure;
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
        const nextSpace = {
          width: bounds.width,
          historyHeight: Math.max(1, playlist.getBoundingClientRect().height - headerHeight),
          gapHeight: bounds.height,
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
        scale: Math.max(width / 1200, historyHeight / 340)};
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
      const aspect = height / width;
      const count = 3.4 + 1.25*sound.energy + 1.35*sound.variation + .8*sin(phase*5);
      satellites ??= Array.from({length: 6}, (_, i) => ({
        x: (i%2 ? 1 : -1)*(.43 - .016*i), y: (i%2 ? 1 : -1)*(.24 - .2*Math.floor(i/2)),
        z: -.12, vx: 0, vy: 0, spinX: 0, spinY: 0, rotation: [0,0,0,1], phase,
      }));
      return satellites.map((body, i) => {
        const rhythm = this.artworkRhythms[i%5];
        const t = phase*(3.6 + 2*rhythm.rate) + i*2.4 + .4*rhythm.offset;
        const side = i%2 ? 1 : -1;
        const excursion = .5 + .5*cos(t);
        const reach = 1 - (1-excursion)**4;
        // A moving center of attraction carries each record away from the
        // spindle, sweeps it around the outer field and draws it home.
        const x = (.5 - hub.x/width)*(reach-1) + side*.44*reach;
        const y = (.5 - hub.y/height)*(reach-1) + .37*sin(t + rhythm.offset)*reach;
        const z = -.13 + .075*sin(2*t);
        const elapsed = (phase - body.phase)*secondsPerRadian;
        if (elapsed > 0) {
          for (let left = Math.min(30, elapsed); left > 0; left -= .25) {
            const dt = Math.min(left, .25);
            body.vx += ((x-body.x)*.045 - body.vx*.36)*dt;
            body.vy += ((y-body.y)*.045 - body.vy*.36)*dt;
            const step = dt / Math.max(1, Math.hypot(body.vx, body.vy*aspect)/.006);
            body.x += body.vx*step;
            body.y += body.vy*step;
            body.z += (z-body.z)*dt*.24;
          }
          // Compose the world-space spin with the current orientation.
          // Free rotation has no preferred face and needs no substeps.
          const speed = Math.hypot(body.spinX,body.spinY);
          if (speed) {
            const half = elapsed*speed/2, scale = sin(half)/speed;
            const a = body.spinX*scale, b = body.spinY*scale, c = cos(half);
            const [qx,qy,qz,qw] = body.rotation;
            body.rotation = [c*qx+a*qw+b*qz, c*qy+b*qw-a*qz,
              c*qz+a*qy-b*qx, c*qw-a*qx-b*qy];
          }
          body.phase = phase;
        }
        const visibility = Math.max(0, Math.min(1, count-i));
        // Introduce contact area with the fade so a returning satellite
        // cannot suddenly shove another record a whole diameter away.
        const r = Math.min(1, .01+visibility*3)*Math.min(hub.radius, height*.14)*(.32 - i*.034)*
          (1 + .13*sound.energy + .15*cos(t*1.6));
        return {x: width*(.5 + body.x), y: height*(.5 + body.y), z: height*body.z,
          vx: width*body.vx, vy: height*body.vy, rotation: body.rotation,
          r, opacity: visibility*(.68 - .055*i)};
      });
    },
    contactRecords(paths, radii) {
      const records = this.recordEchoes;
      const {width, height} = this.waveFrame;
      const phase = this.artworkPhase;
      flex ??= new Float32Array(14*(steps+1)*2);
      const dt = Math.max(0, phase-(contactPhase ?? phase))*secondsPerRadian;
      const decay = Math.exp(-.85*dt);
      for (let i = 0; i < flex.length; i += 2) {
        paths[2*i] += flex[i] *= decay;
        paths[2*i+1] += flex[i+1] *= decay;
      }
      contactPhase = phase;
      resolveRecordContacts(records, this.recordHub, paths, radii, flex, steps);
      records.forEach((disc, i) => {
        const body = satellites[i];
        // Turn about the tangent to the impact. Keep glancing blows small
        // and bound the combined kick when several strands meet at once.
        const dx = disc.vx - body.vx*width, dy = disc.vy - body.vy*height;
        const impact = Math.hypot(dx, dy);
        const kick = .35*Math.min(1,impact/4)/Math.max(14,disc.r,impact);
        const sx = body.spinX - dy*kick, sy = body.spinY - dx*kick;
        const limit = Math.max(1,Math.hypot(sx,sy)/.36);
        body.spinX = sx/limit;
        body.spinY = sy/limit;
        body.x = disc.x/width - .5;
        body.y = disc.y/height - .5;
        body.vx = disc.vx/width;
        body.vy = disc.vy/height;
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
      const {width, gapHeight} = this.drawingSpace;
      const {x: cx, y: cy} = this.recordHub;
      const slot = this.artworkView.connectedSlot;
      const screenX = value => cx + (value - this.junctionHub.x)*width/1000;
      const preview = activeStream !== slot && this.queueCenters[activeStream] != null;
      return {slot, active: activeStream, x: screenX(this.junctionX),
        activeX: preview ? screenX(this.queueCenters[activeStream]) : null,
        top: cy - gapHeight*this.junctionHub.y/112, height: gapHeight};
    },
    layoutHistory(follow) {
      const scroller = this.$refs.playlist?.querySelector('.radio-track-scroll');
      const space = scroller?.querySelector('.radio-history-space');
      const history = scroller?.querySelector('.radio-history');
      if (!space || !history || !scroller.clientHeight) return;
      const headerHeight = scroller.querySelector('thead')?.getBoundingClientRect().height || 0;
      const rowHeight = history.querySelector('tr')?.getBoundingClientRect().height || 48;
      const height = Math.max(0, scroller.clientHeight - headerHeight - history.getBoundingClientRect().height);
      this.$refs.playlist.style.setProperty('--radio-table-head', headerHeight + 'px');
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
        const history = Math.max(0, Math.min(height * .52, height - junction - 120,
          Math.max(140, window.innerHeight * .5 - top - 16)));
        session.style.setProperty('--radio-history-height', history + 'px');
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

// Resolve strand and record silhouettes in CSS pixels regardless of depth.
function resolveRecordContacts(records, hub, paths, radii, flex, steps) {
  const stride = 4*(steps+1);
  // Project the tilted vinyl and its thin edge onto the contact normal.
  // The simulation uses screen Y, opposite to the renderer's world Y.
  function contactRadius(disc, nx, ny) {
    const [x,y,z,w] = disc.rotation;
    const dot = 2*((x*z+w*y)*nx - (y*z-w*x)*ny);
    return disc.r*(Math.sqrt(Math.max(0, 1-dot*dot)) + .018*Math.abs(dot));
  }
  // Displace the contact segment and taper the bend by arc length on both
  // sides. The same strand can cross this spot again elsewhere in the loop.
  function bend(start, k, dx, dy, radius) {
    for (const direction of [-1, 1]) {
      let j = start + 4*((direction < 0 ? k : k+1) % steps);
      let arc = 0;
      for (let n = 0; n < steps/2 && arc < 3*radius; ++n) {
        const weight = .5 + .5*Math.cos(Math.PI*arc/(3*radius));
        const next = start + (j-start + direction*4 + steps*4) % (steps*4);
        arc += Math.hypot(paths[next]-paths[j], paths[next+1]-paths[j+1]);
        paths[j] += dx*weight;
        paths[j+1] += dy*weight;
        flex[j/2] += dx*weight;
        flex[j/2+1] += dy*weight;
        j = next;
      }
    }
    paths[start+4*steps] = paths[start];
    paths[start+4*steps+1] = paths[start+1];
    flex[start/2+2*steps] = flex[start/2];
    flex[start/2+2*steps+1] = flex[start/2+1];
  }
  // Start with a broad bend. Share the load if another surface blocks it,
  // then fit the remaining local folds around the settled records.
  for (let pass = 0; pass < 5; ++pass) {
    const compliance = pass === 0 ? .78 : pass === 1 ? .5 : 1;
    let touched = false;
    for (let i = 0; i < records.length; ++i) {
      const disc = records[i];
      if (disc.opacity < .005) continue;
      for (let h = -1; h < i; ++h) {
        const other = h < 0 ? hub : records[h];
        if (other.opacity < .005) continue;
        const dx = disc.x-other.x, dy = disc.y-other.y;
        const distance = Math.hypot(dx, dy);
        const nx = distance ? dx/distance : 1, ny = distance ? dy/distance : 0;
        const overlap = contactRadius(disc,nx,ny) + (h < 0 ? hub.radius : contactRadius(other,nx,ny)) - distance;
        if (overlap <= .001) continue;
        touched = true;
        const share = h < 0 ? 1 : other.r**2/(disc.r**2 + other.r**2);
        const speed = (disc.vx-(other.vx ?? 0))*nx + (disc.vy-(other.vy ?? 0))*ny;
        const impulse = -1.65*Math.min(speed, 0);
        disc.x += nx*overlap*share;
        disc.y += ny*overlap*share;
        disc.vx += nx*impulse*share;
        disc.vy += ny*impulse*share;
        if (h >= 0) {
          other.x -= nx*overlap*(1-share);
          other.y -= ny*overlap*(1-share);
          other.vx -= nx*impulse*(1-share);
          other.vy -= ny*impulse*(1-share);
        }
      }
      for (let row = 0; row < radii.length; ++row) {
        if (!radii[row]) continue;
        const clearance = disc.r + radii[row], start = row*stride;
        for (let k = 0, j = start; k < steps; ++k, j += 4) {
          const x = paths[j], y = paths[j+1], endX = paths[j+4], endY = paths[j+5];
          if (disc.x < Math.min(x,endX)-clearance || disc.x > Math.max(x,endX)+clearance ||
              disc.y < Math.min(y,endY)-clearance || disc.y > Math.max(y,endY)+clearance) continue;
          const dx = endX-x, dy = endY-y, length2 = dx*dx + dy*dy;
          if (!length2) continue;
          const t = Math.max(0, Math.min(1, ((disc.x-x)*dx + (disc.y-y)*dy)/length2));
          const rx = disc.x-x-t*dx, ry = disc.y-y-t*dy;
          const distance = Math.hypot(rx, ry);
          const nx = distance ? rx/distance : -dy/Math.sqrt(length2);
          const ny = distance ? ry/distance : dx/Math.sqrt(length2);
          const overlap = contactRadius(disc,nx,ny) + radii[row] - distance;
          if (overlap <= .001) continue;
          touched = true;
          const speed = disc.vx*nx + disc.vy*ny;
          const impulse = -1.65*Math.min(speed, 0);
          disc.vx += impulse*nx;
          disc.vy += impulse*ny;
          const give = overlap*compliance;
          disc.x += nx*(overlap-give);
          disc.y += ny*(overlap-give);
          bend(start, k, -nx*give, -ny*give, clearance/(1+pass**3));
        }
      }
    }
    if (!touched) break;
  }
}
