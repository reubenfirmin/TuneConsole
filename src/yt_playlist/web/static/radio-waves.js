import * as THREE from './vendor/three.module.js';

// World units are CSS pixels in the plane of the record, with +Z toward
// the listener. Aim through the folds on each side, behind the record plane.
const lighting = `
  uniform vec2 viewport;
  uniform vec3 hub;
  uniform float radius;
  uniform vec4 beams[2];
  uniform vec3 colors[7];
  uniform float phase;
  varying vec3 world;

  vec3 reflected(vec3 ray, vec3 tint, vec3 n, float polish) {
    vec3 halfVector = normalize(ray + normalize(cameraPosition - world));
    float diffuse = max(0., dot(n, ray));
    float reflection = pow(max(0., dot(n, halfVector)), polish);
    return tint * diffuse + mix(tint, vec3(1.), .32) * 1.65 * reflection;
  }

  vec3 spot(int side, vec3 tint, vec3 n, float polish) {
    vec4 beam = beams[side];
    vec3 source = vec3(float(side) * viewport.x, -viewport.y, .36 * viewport.y);
    vec3 aim = vec3(beam.xy * viewport, -.1 * viewport.y);
    vec3 ray = normalize(source - world);
    float cone = smoothstep(beam.z, .992, dot(ray, normalize(source - aim)));
    return beam.w * cone * reflected(ray, mix(tint, vec3(1.), .14), n, polish);
  }

  vec3 illuminate(vec3 n, float polish) {
    vec3 left = mix(colors[2], colors[3], .42);
    vec3 right = mix(colors[1], colors[4], .42);
    return spot(0, left, n, polish) + spot(1, right, n, polish);
  }

  vec3 recordTint() {
    return mix(colors[1], colors[2], smoothstep(-radius, radius, world.x - hub.x));
  }

  vec3 recordLight(vec3 n, float polish) {
    vec3 ray = hub - world;
    float falloff = 1. / (1. + dot(ray,ray) / (9.*radius*radius));
    return falloff * reflected(normalize(ray), recordTint(), n, polish);
  }
`;

const coverShader = `
  uniform sampler2D previousArt;
  uniform sampler2D art;
  uniform float progress;
  vec4 coverAt(vec2 uv, float offset) {
    float weight = smoothstep(offset, offset + .74, progress);
    return mix(texture2D(previousArt, uv), texture2D(art, uv), weight);
  }
`;

// The two sides of a strip share a center and tangent. Rotate its width
// vector about the tangent, so a twist changes both silhouette and normal.
const vertexShader = `
  uniform sampler2D lines;
  uniform float ink[14];
  uniform float phase;
  uniform float widths[14];
  uniform float radii[14];
  uniform vec2 accent;
  varying vec3 profile;
  varying vec3 world;
  varying vec3 normalWorld;
  varying vec3 widthAxis;
  varying float alpha;
  flat varying float row;
  varying float across;
  varying float along;
  void main() {
    ivec2 cell = ivec2(position.xy);
    int end = textureSize(lines, 0).x - 1;
    int left = cell.x == 0 ? end-1 : cell.x-1;
    int right = cell.x == end ? 1 : cell.x+1;
    vec4 point = texelFetch(lines, cell, 0);
    vec3 center = point.xyz;
    along = point.w;
    vec3 prev = texelFetch(lines, ivec2(left, cell.y), 0).xyz;
    vec3 next = texelFetch(lines, ivec2(right, cell.y), 0).xyz;
    vec3 tangent = normalize(next - prev);
    vec3 side = normalize(cross(tangent, vec3(0., 0., 1.)));
    vec3 face = cross(side, tangent);
    float t = position.x / float(end);
    row = position.y;
    float turn = 6.2831853 * t;
    float spread = widths[cell.y];
    float split = accent.x * spread;
    float facet = accent.y * spread;
    float ridge = 1. - abs(2. * fract(t * 12. + phase*.24) - 1.);
    profile = vec3(spread, split, facet);
    float twist = .86 * sin(3. * turn + .21 * row + phase * 3.) +
      facet * (ridge - .5) * 1.7;
    widthAxis = cos(twist) * side + sin(twist) * face;
    normalWorld = cross(widthAxis, tangent);
    across = position.z;
    float radius = mix(1.3, radii[cell.y], mix(1., .35+.65*ridge, facet));
    world = center + across * radius * widthAxis;
    alpha = ink[cell.y];
    gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.);
  }
`;

const fragmentShader = lighting + coverShader + `
  uniform float strength;
  uniform float glow;
  varying vec3 profile;
  varying vec3 normalWorld;
  varying vec3 widthAxis;
  varying float alpha;
  flat varying float row;
  varying float across;
  varying float along;
  void main() {
    float x = world.x / viewport.x;
    float edge = 1. - smoothstep(.15, 1., abs(across));
    vec3 n = normalize(normalWorld);
    if (n.z < 0.) n = -n;
    // A rolled edge catches the light as the broad face turns away.
    vec3 normal = normalize(n + .52 * across * widthAxis);
    vec3 light = illuminate(normal, 54.);
    float shine = max(light.b, max(light.r, light.g));
    vec3 ink = mix(colors[2], colors[1], smoothstep(.2, .8, x));
    float opacity = edge * (.105 + .34 * shine);
    // Keep one pigment per contour through its twists and crossings.
    // The last four colors dissolve with the cover and its spotlights.
    vec3 pigment = colors[3 + int(mod(row, 4.))];
    ink = mix(ink, pigment, .94 * glow);
    opacity += edge * .048 * glow;
    if (profile.x > .001) {
      // Every trace can carry a slice. Reflect at each end of the cover
      // to keep the joins continuous.
      float u = 1. - abs(2. * fract(along) - 1.);
      float v = (mod(row, 4.) + .5 + .5 * across) / 4.;
      vec4 strip = coverAt(vec2(u, v), .26 * x);
      // Tint the paper, preserve the printed color and dark details.
      float high = max(strip.r, max(strip.g, strip.b));
      float chroma = high - min(strip.r, min(strip.g, strip.b));
      vec3 printColor = mix(ink * high, strip.rgb, .12 + .88 * smoothstep(.02, .34, chroma));
      ink = mix(ink, printColor, strip.a * profile.x);
      float bevel = smoothstep(.74, .96, abs(across));
      float threads = smoothstep(.24, .98, cos(across * 12.56637));
      float sheet = (1. - smoothstep(.92, 1., abs(across))) *
        (.03 + strip.a * .13 + .24 * shine + .085 * bevel + .04 * profile.z);
      opacity = mix(opacity, sheet * mix(1., .09 + 1.28 * threads, profile.y), profile.x);
    }
    opacity *= alpha * strength;
    if (opacity < .006) discard;
    // Keep the brightest highlights clear of the Home navigation text.
    float top = smoothstep(.0, .13, -world.y / viewport.y);
    vec3 lit = ink * (.46 + .48 * light) + .22 * light;
    lit += glow * (ink * (.13 + .08 * light) - .10 * light);
    gl_FragColor = vec4(lit, min(.72, opacity) * (.24 + .76 * top));
  }
`;

const vinylShader = lighting + coverShader + `
  uniform vec3 ground;
  uniform float hole;
  uniform float labelRadius;
  uniform vec4 warp;
  #ifdef SATELLITE
    varying vec2 face;
    varying float faceSide;
    varying mat3 orientation;
    varying float opacity;
  #endif
  void main() {
    #ifdef SATELLITE
    vec2 p = face;
    #else
    vec2 p = (world.xy - hub.xy) / radius;
    #endif
    float r = length(p);
    vec2 radial = p / max(r, .001);
    // Concentric groove normals catch the two lights at different angles.
    #ifdef SATELLITE
    float groove = sin(r * 42.);
    #else
    float groove = sin(r * 119. * .99);
    #endif
    float glint = sin(atan(p.y, p.x) * 2. + phase * 9.);
    vec3 n = normalize(vec3(radial * (.36 * groove + .17 * glint), 1.));
    #ifdef SATELLITE
    n = orientation * (faceSide == 0. ? vec3(radial,0.) : vec3(n.xy,n.z*faceSide));
    #endif
    vec3 light = illuminate(n, 62.);
    float rim = smoothstep(.976, 1., r);
    vec3 sheen = light * (.12 + .095 * glint) + colors[0] * (.038 + .027 * groove);
    vec3 vinyl = ground + sheen + rim * .38 * colors[2];
    #ifdef SATELLITE
    vec4 label = coverAt(.5 + .83 * vec2(p.x*faceSide,p.y), .13 + .13 * p.x);
    float band = smoothstep(.05, .10, r) * (1. - smoothstep(.56, .6, r));
    gl_FragColor = vec4(mix(vinyl, label.rgb, band * label.a), opacity);
    #else
    // Invert the square-to-annulus mapping. The first visible ring samples
    // the very center of the cover, and the outer ring reaches all corners.
    float inner = (hole + 3.) / radius;
    float outer = labelRadius / radius;
    float extent = clamp((r - inner) / (outer - inner), 0., 1.);
    // Slowly turn the distortion through the label. Pin both boundaries
    // so the whole image stays visible as the interior stretches.
    float theta = atan(p.y,p.x);
    float bend = sin(3.141593*extent);
    float turn = warp.z * bend * sin(2.*theta + warp.x);
    extent += warp.w * bend * sin(3.*theta - warp.y);
    vec2 dir = vec2(cos(theta+turn),sin(theta+turn));
    vec2 square = dir / max(abs(dir.x), abs(dir.y));
    vec4 label = coverAt(.5 + .5 * extent * square, .13 + .13 * p.x);
    float band = smoothstep(inner - .012, inner, r) * (1. - smoothstep(outer-.012, outer, r));
    gl_FragColor = vec4(mix(vinyl, label.rgb, band * label.a * .96), 1.);
    #endif
  }
`;

const haloShader = lighting + `
  uniform float glow;
  void main() {
    vec2 p = (world.xy - hub.xy) / radius;
    float haze = exp(-7. * max(0., length(p) - 1.));
    gl_FragColor = vec4(recordTint(), .23 * glow * haze);
  }
`;

// Sample the cover once, on load. Pick the strongest accent in each
// half so a dark border doesn't swallow the color of a small motif.
function accents(image, palette) {
  const tile = document.createElement('canvas');
  tile.width = tile.height = 24;
  const ctx = tile.getContext('2d');
  ctx.drawImage(image, 0, 0, 24, 24);
  const pixels = ctx.getImageData(0, 0, 24, 24).data;
  const scores = [0, 0, 0], colors = palette.map(c => c.clone());
  for (let i = 0; i < pixels.length; i += 4) {
    const r = pixels[i], g = pixels[i+1], b = pixels[i+2];
    const high = Math.max(r, g, b);
    const score = (high - Math.min(r, g, b) + high * .35) * pixels[i+3];
    const side = (i / 4) % 24 < 12 ? 2 : 1;
    if (score <= scores[side]) continue;
    scores[side] = score;
    const scale = Math.max(70, high);
    colors[side].setRGB(r / scale, g / scale, b / scale).lerp(palette[side], .28);
  }
  colors[0].lerpColors(colors[1], colors[2], .5);
  // A small printed accent can disappear in the two broad lighting colors.
  // Sample at finer resolution once per cover and keep distinct hue peaks.
  tile.width = tile.height = 72;
  ctx.drawImage(image, 0, 0, 72, 72);
  const data = ctx.getImageData(0, 0, 72, 72).data;
  const bins = Array.from({length: 12}, () => ({peak: 0, total: 0}));
  const sample = new THREE.Color(), hsl = {};
  for (let i = 0; i < data.length; i += 4) {
    const r = data[i], g = data[i+1], b = data[i+2];
    const chroma = (Math.max(r,g,b) - Math.min(r,g,b)) * data[i+3]/255;
    if (chroma < 36) continue;
    sample.setRGB(r/255,g/255,b/255).getHSL(hsl);
    const bin = bins[Math.round(hsl.h*12) % 12];
    bin.total += chroma;
    if (chroma > bin.peak) {
      bin.peak = chroma;
      bin.hue = hsl.h;
      bin.color = new THREE.Color().setHSL(hsl.h, Math.max(.86,hsl.s), .57);
    }
  }
  const picks = [];
  const rank = bin => bin.peak * Math.log1p(bin.total);
  bins.sort((a,b) => rank(b)-rank(a));
  for (const bin of bins) {
    // Reuse the dominant pigment before promoting tiny flecks or a
    // neighboring shade of an accent to a full set of strands.
    if (!bin.peak || rank(bin) < .22*rank(bins[0])) break;
    if (picks.some(p => Math.cos(2*Math.PI*(p.hue-bin.hue)) > .5)) continue;
    picks.push(bin);
    if (picks.length === 4) break;
  }
  // Space the strongest hue between the two accents on a three-color cover.
  if (picks.length === 3) picks.splice(2, 0, picks[0]);
  for (let i = 0; i < 4; ++i)
    colors[3+i] = picks.length ? picks[i % picks.length].color : colors[1+i%2];
  return colors;
}

// Each pair winds around one vertical axis. The second pair marks the
// playing stream while the listener previews another one.
function createHelix(uniforms) {
  const vertices = [], indices = [], sides = 12, segments = 240;
  // A turn spans about two diameters. Offset the strands from opposite
  // poles so their folds alternate between a narrow and a wide groove.
  // Ten turns per 720-second artwork cycle rotate the entire pair about Y.
  const radians = 12*Math.PI, coilRadius = .038;
  const winding = `
    float angleAt(float t, float side) {
      float a = t*${radians};
      return a + phase*10. + side*(.44 + .21*sin(a/4.));
    }
    float slopeAt(float t, float side) {
      return ${radians}*(1. + side*.0525*cos(t*${radians}/4.));
    }`;
  for (let strand = 0; strand < 4; strand++) {
    for (let k = 0; k <= segments; k++) {
      for (let j = 0; j < sides; j++) {
        const a = vertices.length/3, b = j === sides-1 ? a+1-sides : a+1;
        vertices.push(k/segments, strand, j*2*Math.PI/sides);
        if (k < segments) indices.push(a,b,a+sides, b,b+sides,a+sides);
      }
    }
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setIndex(indices);
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(vertices, 3));
  // The ribbon and glass use the same moving light positions.
  const lamps = winding + `
    uniform vec4 helix;
    uniform float drift;
    // In tube coordinates t=1 is the lower fitting. Illuminate a widening
    // cone along the axis, attenuating with distance from that fitting.
    float beam(float radial, float t) {
      float rise = 1.-t;
      float width = helix.w*(.015 + .014*rise);
      return exp(-1.6*radial*radial/(width*width))/(1.+.68*rise*rise);
    }
    float lightFromWire(vec3 p, float side) {
      float delta = mod(p.y*helix.w - side*drift + 2.5, 5.) - 2.5;
      float t = p.y - delta/helix.w;
      float angle = angleAt(t,side);
      vec2 source = side*${coilRadius}*helix.w*vec2(cos(angle), sin(angle));
      vec2 gap = p.xz-source;
      float fade = smoothstep(0., 5., min(t, 1.-t)*helix.w);
      return fade*exp(-.13*(dot(gap,gap) + delta*delta));
    }
    float spill(vec3 p) {
      return lightFromWire(p, 1.) + lightFromWire(p, -1.);
    }`;
  const vertexShader = 'uniform float phase;\n' + winding + `
    uniform vec4 helix;
    uniform float glassRadius;
    uniform float radius;
    varying vec3 world;
    varying vec3 surface;
    varying vec3 toLamp;
    varying float across;
    varying float flow;
    varying float facing;
    flat varying float ghost;
    void main() {
      ghost = step(1.5, position.y);
      float side = 1. - 2.*mod(position.y, 2.);
      float t = position.x;
      float angle = angleAt(t,side);
      vec3 radial = side*vec3(cos(angle), 0., sin(angle));
      float coil = ${coilRadius}*helix.w;
      // Flatten the cross-section against the cylinder. Its wide face
      // rolls away at the sides, exposing the unlit back of the ribbon.
      float pitch = coil*slopeAt(t,side);
      vec3 tangent = normalize(vec3(-radial.z*pitch, -helix.w, radial.x*pitch));
      vec3 lateral = cross(radial,tangent);
      float halfWidth = helix.w*mix(.0085,.005,ghost);
      float thickness = .43;
      across = halfWidth*cos(position.z);
      vec3 local = (coil+thickness*sin(position.z))*radial + across*lateral;
      toLamp = vec3(0.,(t-1.025)*helix.w,0.) - local;
      surface = normalize(radial*halfWidth*sin(position.z) + lateral*thickness*cos(position.z));
      if (ghost < .5) {
        // Trace the view ray through the cylindrical wall back to this
        // vertex. The rear strand receives more magnification at the rim.
        vec2 inside = local.xz/glassRadius;
        float x = inside.x;
        for (int i = 0; i < 3; ++i) {
          vec2 wall = vec2(x, sqrt(1.-x*x));
          vec2 ray = refract(vec2(0., -1.), wall, 1./1.10);
          x = clamp(inside.x - ray.x*(inside.y-wall.y)/ray.y, -.99, .99);
        }
        local.x = x*glassRadius;
      }
      vec3 point = vec3(mix(helix.x, helix.y, ghost), -helix.z - t*helix.w, .45*radius + 20. - 30.*ghost)
        + local;
      point.y = clamp(point.y, -helix.z-helix.w, -helix.z);
      facing = radial.z;
      flow = side*t*helix.w;
      world = vec3(mix(point.xy, cameraPosition.xy, point.z/cameraPosition.z), point.z);
      gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.);
    }`;
  const fragmentShader = lighting + `
    uniform float drift;
    uniform vec4 helix;
    uniform vec3 streamInk;
    uniform vec3 activeInk;
    varying vec3 surface;
    varying vec3 toLamp;
    varying float across;
    varying float flow;
    varying float facing;
    flat varying float ghost;
    void main() {
      if (ghost > .5) {
        gl_FragColor = vec4(activeInk, .24);
        return;
      }
      vec3 n = normalize(surface);
      // The lower lamp grazes the ribbon edges. Thin vinyl transmits
      // some of the light hitting the opposite face through to the LEDs.
      vec3 ray = normalize(toLamp);
      float incidence = dot(n,ray);
      float through = max(0., -incidence);
      float direct = max(0., incidence);
      float falloff = 1./(1.+.8*length(toLamp)/helix.w);
      float front = smoothstep(-.14,.24,facing);
      float d = length(vec2((mod(flow-drift+2.5,5.)-2.5)*1.25, across));
      float led = 1.-smoothstep(.52,1.25,d);
      vec3 pearl = vec3(.82,.96,1.);
      vec3 lamp = mix(streamInk,recordTint(),.3);
      vec3 ribbon = lamp*falloff*(1.35*direct + .6*through);
      ribbon += .16*recordLight(n, 28.);
      ribbon += .13*streamInk*exp(-.19*d*d)*front;
      ribbon = mix(ribbon,pearl+.16*streamInk,led*front);
      gl_FragColor = vec4(ribbon, 1.);
    }`;
  const coil = new THREE.Mesh(geometry, new THREE.ShaderMaterial({uniforms, vertexShader, fragmentShader}));
  coil.frustumCulled = false;
  const glass = new THREE.Mesh(new THREE.CylinderGeometry(1, 1, 1, 32, 1, true), new THREE.ShaderMaterial({
    uniforms, transparent: true, depthWrite: false,
    vertexShader: `
      uniform vec4 helix;
      uniform float glassRadius;
      uniform float radius;
      varying vec3 world;
      varying vec2 wall;
      varying float t;
      void main() {
        wall = position.xz;
        t = .5-position.y;
        float z = .45*radius + 20. + glassRadius*wall.y;
        vec2 xy = vec2(helix.x + glassRadius*wall.x, -helix.z - t*helix.w);
        world = vec3(mix(xy, cameraPosition.xy, z/cameraPosition.z), z);
        gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.);
      }`,
    fragmentShader: lighting + lamps + `
      uniform vec3 streamInk;
      uniform float glassRadius;
      varying vec2 wall;
      varying float t;
      void main() {
        vec2 n = normalize(wall);
        float rim = pow(1.-n.y, 1.4);
        vec3 normal = vec3(n.x, 0., n.y);
        vec3 light = recordLight(normal, 18.) + .16*illuminate(normal, 24.);
        float shine = max(light.r, max(light.g, light.b));
        vec3 silver = vec3(.80,.90,1.);
        float endDistance = min(t,1.-t)*helix.w;
        if (endDistance < 4.5) {
          float seal = 1.-smoothstep(.35,1.,min(abs(endDistance-1.),abs(endDistance-3.5)));
          float fluting = pow(max(0.,cos(n.x*10.)),3.);
          vec3 cap = mix(streamInk,silver,.75)*(.2+.6*fluting) + .32*light;
          gl_FragColor = vec4(cap*(.5+.55*seal),.94);
          return;
        }
        float glow = spill(vec3(n.x*glassRadius, t, n.y*glassRadius));
        vec3 film = .56*light + glow*mix(streamInk, silver, .45);
        // The lamp sits behind the forward ribbon. Leave the frosted
        // surface and the LEDs' own scattered light in front of it.
        float transmission = 1.;
        for (int i = 0; i < 2; ++i) {
          float side = 1.-2.*float(i);
          float angle = angleAt(t,side);
          float dx = n.x*glassRadius/helix.w - side*cos(angle)*${coilRadius};
          transmission *= 1.-smoothstep(0.,.32,side*sin(angle))*(1.-smoothstep(.009,.019,abs(dx)));
        }
        float shaft = beam(n.x*glassRadius,t)*transmission;
        vec3 lamp = mix(streamInk, recordTint(), .55);
        film += (streamInk + .84*lamp)*sqrt(shaft);
        // The flare fans out from the lower fitting. Keep the grain fixed
        // to the glass so that only the highlights travel with the wires.
        float rise = 1.-t;
        float spread = .18+3.8*rise;
        float flare = exp(-n.x*n.x/(spread*spread)-6.*rise)*transmission;
        vec2 grain = floor(vec2(n.x*glassRadius,t*helix.w)*1.5);
        float frost = .09+.14*fract(sin(dot(grain,vec2(12.9898,78.233)))*43758.5453);
        film = mix(film,silver,frost*sqrt(shaft)+.55*flare);
        film += .36*silver*flare;
        float alpha = .025+.18*rim+.08*pow(abs(n.x),3.)+.45*frost+.32*flare;
        gl_FragColor = vec4(film, min(1., alpha+.26*shine+.19*glow+.76*sqrt(shaft)));
      }`,
  }));
  glass.frustumCulled = false;
  // Light spilling from the upper fitting falls across the lower lip
  // of the smoked glass panel. Use the same center during a stream change.
  const pool = new THREE.Mesh(new THREE.PlaneGeometry(1,1), new THREE.ShaderMaterial({
    uniforms, transparent: true, depthWrite: false,
    vertexShader: `
      uniform vec4 helix;
      varying vec3 world;
      varying vec2 offset;
      void main() {
        offset = vec2(position.x*.88, (position.y+.5)*.18);
        world = vec3(vec2(helix.x,-helix.z) + helix.w*offset,0.);
        gl_Position = projectionMatrix * viewMatrix * vec4(world,1.);
      }`,
    fragmentShader: lighting + `
      uniform vec3 streamInk;
      varying vec2 offset;
      void main() {
        vec3 lamp = mix(streamInk,recordTint(),.55);
        float edge = exp(-21.*offset.x*offset.x - 26.*offset.y);
        float hot = exp(-140.*offset.x*offset.x - 84.*offset.y);
        gl_FragColor = vec4(lamp*(1.+.6*edge)+.35*hot,min(1.,1.12*edge+.7*hot));
      }`,
  }));
  pool.frustumCulled = false;
  return {coil, glass, pool};
}

export function createWaves(canvas, steps, repaint) {
  const renderer = new THREE.WebGLRenderer({
    canvas, alpha: true, premultipliedAlpha: false,
  });
  const scene = new THREE.Scene(), camera = new THREE.PerspectiveCamera(26, 1, 1, 10000);
  const geometry = new THREE.BufferGeometry();
  const vertices = [], indices = [], rows = 14, columns = steps + 1;
  for (let row = 0; row < rows; row++) {
    for (let k = 0; k <= steps; k++) {
      const v = (row * columns + k) * 2;
      vertices.push(k, row, -1, k, row, 1);
      if (k < steps) indices.push(v, v+1, v+2, v+2, v+1, v+3);
    }
  }
  geometry.setIndex(indices);
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(vertices, 3));
  const points = new Float32Array(columns * 2), depth = new Float32Array(columns);
  const centers = new Float32Array(rows * columns * 4);
  const radii = new Float32Array(rows);
  const lines = new THREE.DataTexture(centers, columns, rows, THREE.RGBAFormat, THREE.FloatType);
  const css = getComputedStyle(canvas);
  const color = name => new THREE.Color(css.getPropertyValue(name).trim());
  const streams = [0, 1, 2, 3].map(i => color('--radio-queue-' + i).convertLinearToSRGB());
  const palette = [...streams.slice(0, 3), ...streams];
  let streamSlot, streamChanged;
  const fromStream = new THREE.Color();
  const uniforms = {
    viewport: {value: new THREE.Vector2()}, lines: {value: lines}, phase: {value: 0},
    ink: {value: new Float32Array(rows)}, colors: {value: palette.map(c => c.clone())},
    hub: {value: new THREE.Vector3()}, radius: {value: 0}, hole: {value: 0},
    beams: {value: [new THREE.Vector4(), new THREE.Vector4()]},
    warp: {value: new THREE.Vector4()}, labelRadius: {value: 0},
    ground: {value: color('--canvas').convertLinearToSRGB()},
    art: {value: null}, previousArt: {value: null}, progress: {value: 1},
    strength: {value: 1}, glow: {value: 0},
    widths: {value: new Float32Array(rows)}, radii: {value: radii}, accent: {value: new THREE.Vector2()},
    helix: {value: new THREE.Vector4()}, glassRadius: {value: 0}, drift: {value: 0},
    streamInk: {value: new THREE.Color()}, activeInk: {value: new THREE.Color()},
  };
  // Write coverage to the transparent canvas. The depth buffer picks the
  // front surface at crossings, independent of the order of the strips.
  const mesh = new THREE.Mesh(geometry, new THREE.ShaderMaterial({
    uniforms, vertexShader, fragmentShader, side: THREE.DoubleSide,
  }));
  mesh.frustumCulled = false;
  const discVertex = `
      varying vec3 world;
      void main() {
        world = (modelMatrix * vec4(position, 1.)).xyz;
        gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.);
      }`;
  const disc = new THREE.Mesh(new THREE.CircleGeometry(1, 160), new THREE.ShaderMaterial({
    uniforms, fragmentShader: vinylShader, vertexShader: discVertex,
  }));
  // Draw all smaller records together, sharing the main cover dissolve.
  const record = new THREE.CylinderGeometry(1, 1, .036, 48).rotateX(Math.PI/2);
  const copies = new THREE.InstancedMesh(record, new THREE.ShaderMaterial({
    uniforms, defines: {SATELLITE: 1}, fragmentShader: vinylShader,
    vertexShader: `
      varying vec3 world;
      varying vec2 face;
      varying float faceSide;
      varying mat3 orientation;
      varying float opacity;
      void main() {
        face = position.xy;
        faceSide = round(normal.z);
        orientation = mat3(instanceMatrix) / length(instanceMatrix[0].xyz);
        opacity = instanceColor.r;
        world = (instanceMatrix * vec4(position, 1.)).xyz;
        world.xy = mix(world.xy, cameraPosition.xy, world.z/cameraPosition.z);
        gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.);
      }`,
  }), 6);
  copies.frustumCulled = false;
  const pose = new THREE.Matrix4(), tint = new THREE.Color();
  const rotation = new THREE.Quaternion(), scale = new THREE.Vector3();
  copies.setColorAt(0, tint);
  const halo = new THREE.Mesh(new THREE.CircleGeometry(1.82, 80), new THREE.ShaderMaterial({
    uniforms, fragmentShader: haloShader, vertexShader: discVertex, depthWrite: false,
  }));
  halo.renderOrder = -1;
  const {coil, glass, pool} = createHelix(uniforms);
  scene.add(halo, mesh, disc, copies, coil, glass, pool);
  // Let the driver compile in parallel while the cover is loading. A first
  // draw before linking completes would block input and the Home panel.
  let ready = false, disposed = false;
  renderer.compileAsync(scene, camera).then(() => {
    if (disposed) return;
    ready = true;
    repaint();
  });
  let cover = '', image;
  let start = 0, fromColors = palette, toColors = palette;
  // Two fixed-size textures suffice even if another track starts halfway
  // through a dissolve. Capture the current mixture only on a cover change.
  const layers = [uniforms.previousArt, uniforms.art].map(uniform => {
    const layer = document.createElement('canvas');
    layer.width = layer.height = 512;
    uniform.value = new THREE.CanvasTexture(layer);
    return layer.getContext('2d');
  });
  let hasCover = false, fromGlow = 0;
  function changeCover(next) {
    const [old, current] = layers;
    const mix = THREE.MathUtils.smoothstep(uniforms.progress.value, .13, .87);
    fromColors = fromColors.map((c, i) => c.clone().lerp(toColors[i], mix));
    fromGlow = uniforms.glow.value;
    old.globalAlpha = mix;
    old.globalCompositeOperation = 'destination-out';
    old.fillRect(0, 0, 512, 512);
    old.globalCompositeOperation = 'lighter';
    if (hasCover) old.drawImage(current.canvas, 0, 0);
    current.clearRect(0, 0, 512, 512);
    if (next) current.drawImage(next, 0, 0, 512, 512);
    toColors = next ? accents(next, palette) : palette;
    uniforms.previousArt.value.needsUpdate = uniforms.art.value.needsUpdate = true;
    hasCover = !!next;
    start = fromGlow > 0 ? performance.now() : 0;
    repaint();
  }
  canvas.addEventListener('webglcontextrestored', repaint);
  return {
    setCover(url) {
      if (cover === url) return;
      cover = url;
      if (image) image.onload = image.onerror = null;
      if (!url) {
        if (hasCover) changeCover(null);
        return;
      }
      image = new Image();
      image.crossOrigin = 'anonymous';
      image.referrerPolicy = 'no-referrer';
      image.onload = () => changeCover(image);
      image.onerror = () => changeCover(null);
      image.src = url;
    },
    render({width, height}, {x, y, radius, label, hole}, phase, {hue, beams, warp, strength, widths, braid, facet}, fill, moving, connector, echoes) {
      if (!ready) return false;
      const size = uniforms.viewport.value;
      const ratio = Math.min(1.5, window.devicePixelRatio);
      if (width !== size.x || height !== size.y || ratio !== renderer.getPixelRatio()) {
        size.set(width, height);
        renderer.setDrawingBufferSize(width, height, ratio);
        const distance = height / (2 * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)));
        camera.position.set(width/2, -height/2, distance);
        camera.aspect = width / height;
        camera.near = distance * .1;
        camera.far = distance * 2;
        camera.updateProjectionMatrix();
      }
      if (disc.position.x !== x || disc.position.y !== -y || disc.scale.x !== radius) {
        disc.position.set(x, -y, 0);
        disc.scale.setScalar(radius);
        halo.position.copy(disc.position);
        halo.scale.copy(disc.scale);
        uniforms.hub.value.copy(disc.position);
        uniforms.radius.value = radius;
      }
      uniforms.hole.value = hole;
      uniforms.labelRadius.value = label;
      uniforms.warp.value.fromArray(warp);
      beams.forEach((beam, i) => uniforms.beams.value[i].fromArray(beam));
      for (let i = 0; i < rows; ++i) {
        uniforms.ink.value[i] = fill(i, points, depth);
        const w = widths[i];
        radii[i] = uniforms.ink.value[i] < .006 ? 0 : 1.3 + w*(7 + (braid ? 4*w : 0));
        for (let k = 0, j = i * columns * 4; k < columns; ++k, j += 4) {
          const zoom = camera.position.z/(camera.position.z-depth[k]);
          centers[j] = width/2 + (points[2*k]-width/2)*zoom;
          centers[j+1] = height/2 + (points[2*k+1]-height/2)*zoom;
          centers[j+2] = depth[k];
        }
      }
      // Contacts move both the records and the projected strand centers.
      // Restore world coordinates before computing texture lengths and normals.
      const records = echoes(centers, radii);
      for (let i = 0; i < rows; ++i) {
        let distance = 0;
        for (let k = 0, j = i * columns * 4; k < columns; ++k, j += 4) {
          const scale = 1-centers[j+2]/camera.position.z;
          centers[j] = width/2 + (centers[j]-width/2)*scale;
          centers[j+1] = -height/2 - (centers[j+1]-height/2)*scale;
          if (k) {
            const dx = centers[j] - centers[j-4], dy = centers[j+1] - centers[j-3], dz = centers[j+2] - centers[j-2];
            distance += Math.sqrt(dx*dx + dy*dy + dz*dz);
            centers[j+3] = distance;
          }
        }
        // Fit an integer number of repeats to the closed loop. Keep that
        // count stable as the audio lengthens and shortens the folds.
        if (distance > 0) {
          for (let j = i * columns * 4 + 3; j < (i + 1) * columns * 4; j += 4)
            centers[j] *= 24 / distance;
        }
      }
      copies.count = 0;
      for (const body of records) {
        if (body.opacity < .005) continue;
        pose.makeRotationFromQuaternion(rotation.fromArray(body.rotation))
          .scale(scale.setScalar(body.r)).setPosition(body.x, -body.y, body.z);
        copies.setMatrixAt(copies.count, pose);
        copies.setColorAt(copies.count++, tint.setScalar(body.opacity));
      }
      copies.instanceMatrix.needsUpdate = copies.instanceColor.needsUpdate = true;
      const {slot, active, activeX} = connector;
      uniforms.helix.value.set(connector.x, activeX ?? connector.x, connector.top, connector.height);
      uniforms.glassRadius.value = connector.height*.052;
      // One artwork revolution takes 720 seconds. Move 1.75 CSS pixels per second.
      uniforms.drift.value = (phase * 720 / (2*Math.PI) * 1.75) % 30;
      coil.geometry.setDrawRange(0, coil.geometry.index.count * (activeX == null ? .5 : 1));
      const now = performance.now();
      if (slot !== streamSlot) {
        fromStream.copy(streamSlot == null ? streams[slot] : uniforms.streamInk.value);
        streamSlot = slot;
        streamChanged = now;
      }
      uniforms.streamInk.value.lerpColors(fromStream, streams[slot], THREE.MathUtils.smoothstep(now-streamChanged, 0, 450));
      uniforms.activeInk.value.copy(streams[active]);
      lines.needsUpdate = true;
      const progress = start && moving ? Math.min(1, (performance.now() - start) / 3600) : 1;
      if (progress === 1) start = 0;
      uniforms.progress.value = progress;
      const mix = THREE.MathUtils.smoothstep(progress, .13, .87);
      uniforms.glow.value = THREE.MathUtils.lerp(fromGlow, Number(hasCover), mix);
      toColors.forEach((c, i) => uniforms.colors.value[i].lerpColors(fromColors[i], c, mix)
        .offsetHSL(hue / 360, 0, 0));
      uniforms.phase.value = phase;
      uniforms.widths.value.set(widths);
      uniforms.accent.value.set(Number(braid), Number(facet));
      uniforms.strength.value = strength;
      renderer.render(scene, camera);
      return hasCover || uniforms.glow.value > 0;
    },
    dispose() {
      disposed = true;
      canvas.removeEventListener('webglcontextrestored', repaint);
      if (image) image.onload = image.onerror = null;
      uniforms.previousArt.value.dispose();
      uniforms.art.value.dispose();
      lines.dispose();
      copies.dispose();
      for (const object of [mesh, disc, copies, halo, coil, glass, pool]) {
        object.geometry.dispose();
        object.material.dispose();
      }
      renderer.dispose();
    },
  };
}
