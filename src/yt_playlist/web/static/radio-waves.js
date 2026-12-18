import * as THREE from './vendor/three.module.js';

// World units are CSS pixels in the plane of the record, with +Z toward
// the listener. Aim through the folds on each side, behind the record plane.
const lighting = `
  uniform vec2 viewport;
  uniform vec3 hub;
  uniform float radius;
  uniform vec4 beams[2];
  uniform vec2 beamColor;
  uniform vec3 colors[7];
  uniform float phase;
  uniform float glow;
  varying vec3 world;

  vec3 reflected(vec3 ray, vec3 tint, vec3 n, float polish) {
    vec3 halfVector = normalize(ray + normalize(cameraPosition - world));
    float diffuse = max(0., dot(n, ray));
    float reflection = pow(max(0., dot(n, halfVector)), polish);
    return tint * diffuse + mix(tint, vec3(1.), .32) * 1.65 * reflection;
  }

  vec3 spot(int side, vec3 tint, vec3 n, float polish) {
    vec4 beam = beams[side];
    vec3 source = vec3(float(side) * viewport.x, -viewport.y, .44 * viewport.y);
    vec3 aim = vec3(beam.xy * viewport, -.32 * viewport.y);
    vec3 ray = normalize(source - world);
    float cone = smoothstep(beam.z, .992, dot(ray, normalize(source - aim)));
    return beam.w * cone * reflected(ray, mix(tint, vec3(1.), .14), n, polish);
  }

  float depthCue(float z) {
    return mix(.74, 1.12, smoothstep(-.62 * viewport.y, -.06 * viewport.y, z));
  }

  vec3 illuminate(vec3 n, float polish) {
    vec3 left = mix(colors[2], mix(colors[3], colors[5], beamColor.x), .32 + .52 * beamColor.x);
    vec3 right = mix(colors[1], mix(colors[4], colors[6], glow * beamColor.y), .32 + .52 * beamColor.y);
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
    vec3 seg = next - prev;
    vec3 tangent = normalize(length(seg) > 1e-4 ? seg : vec3(1., 0., 0.));
    vec3 planar = cross(tangent, vec3(0., 0., 1.));
    vec3 side = normalize(length(planar) > 1e-4 ? planar : vec3(0., 1., 0.));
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
  uniform float strandWeight;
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
    float opacity = edge * (.075 + .39 * shine);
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
    opacity *= alpha * strength * mix(.62, 1., strandWeight);
    if (opacity < .006) discard;
    // Keep the brightest highlights clear of the Home navigation text.
    float top = smoothstep(.0, .13, -world.y / viewport.y);
    float depthMod = depthCue(world.z);
    vec3 lit = (ink * (.26 + .62 * light) + .26 * light) * depthMod;
    lit += glow * (ink * (.11 + .12 * light) - .09 * light) * depthMod;
    gl_FragColor = vec4(lit, min(.78, opacity) * (.24 + .76 * top));
  }
`;

const surfaceVertexShader = `
  uniform sampler2D lines;
  uniform float surfaceClosed;
  varying vec3 world;
  varying vec3 surfaceNormal;
  varying float vFrac;
  flat varying float bandIndex;
  varying float along;
  varying float uCoord;
  varying float bandSpan;
  void main() {
    int k = int(position.x);
    int b = int(position.y);
    int rowsCount = textureSize(lines, 0).y;
    int end = textureSize(lines, 0).x - 1;
    int left = k == 0 ? end - 1 : k - 1;
    int right = k == end ? 1 : k + 1;
    int rowA = b;
    int rowB = (b + 1) % rowsCount;
    vec4 ptA = texelFetch(lines, ivec2(k, rowA), 0);
    vec4 ptB = texelFetch(lines, ivec2(k, rowB), 0);
    int activeRow = position.z > .5 ? rowB : rowA;
    int vDown = activeRow > 0 ? activeRow - 1 : (surfaceClosed > .5 ? rowsCount - 1 : 0);
    int vUp = activeRow < rowsCount - 1 ? activeRow + 1 : (surfaceClosed > .5 ? 0 : rowsCount - 1);
    vec3 pL = texelFetch(lines, ivec2(left, activeRow), 0).xyz;
    vec3 pR = texelFetch(lines, ivec2(right, activeRow), 0).xyz;
    vec3 pD = texelFetch(lines, ivec2(k, vDown), 0).xyz;
    vec3 pU = texelFetch(lines, ivec2(k, vUp), 0).xyz;
    vec3 dPu = pR - pL;
    vec3 dPv = pU - pD;
    vec3 rawN = cross(dPu, dPv);
    surfaceNormal = length(rawN) > 1e-4 ? normalize(rawN) : vec3(0., 0., 1.);
    world = mix(ptA.xyz, ptB.xyz, position.z);
    bandSpan = length(ptB.xyz - ptA.xyz);
    vFrac = position.z;
    bandIndex = float(b);
    along = mix(ptA.w, ptB.w, position.z);
    uCoord = position.x / float(end);
    gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.);
  }
`;

const surfaceFragmentShader = lighting + coverShader + `
  uniform float strength;
  uniform float surfaceBands[14];
  uniform float surfaceClosed;
  uniform float surfaceFacet;
  uniform vec2 surfaceWave;
  varying vec3 surfaceNormal;
  varying float vFrac;
  flat varying float bandIndex;
  varying float along;
  varying float uCoord;
  varying float bandSpan;
  void main() {
    if (bandIndex > 12.5 && surfaceClosed < .01) discard;
    float bandOpen = surfaceBands[int(bandIndex)];
    if (bandOpen < .008) discard;
    float spanMask = 1. - smoothstep(.32 * viewport.y, .58 * viewport.y, bandSpan);
    if (spanMask < .01) discard;
    float localOpen = clamp(bandOpen * 1.25 -
      .25 * (.5 + .5 * sin(6.2831853 * uCoord * 3. + bandIndex * 1.3 + surfaceWave.x)) * (1. - bandOpen), 0., 1.);
    float edgeDist = min(vFrac, 1. - vFrac) * 2.;
    float bridge = (1. - smoothstep(max(0., localOpen - .18), localOpen + .02, edgeDist)) * spanMask;
    if (bridge < .008) discard;
    vec3 n = normalize(surfaceNormal);
    vec3 viewDir = normalize(cameraPosition - world);
    if (dot(n, viewDir) < 0.) n = -n;
    vec3 light = illuminate(n, mix(36., 72., surfaceFacet)) + .32 * recordLight(n, 28.);
    float fresnel = pow(1. - max(0., dot(n, viewDir)), 2.2);
    float depthMod = depthCue(world.z);
    float x = world.x / viewport.x;
    vec3 baseInk = mix(colors[2], colors[1], smoothstep(.2, .8, x));
    vec3 pigment = colors[3 + int(mod(bandIndex, 4.))];
    vec3 ink = mix(baseInk, pigment, .92 * glow);
    float u = 1. - abs(2. * fract(along * .25) - 1.);
    float v = (mod(bandIndex, 4.) + vFrac) / 4.;
    vec4 strip = coverAt(vec2(u, v), .26 * x);
    float high = max(strip.r, max(strip.g, strip.b));
    float chroma = high - min(strip.r, min(strip.g, strip.b));
    vec3 printColor = mix(ink * high, strip.rgb, .10 + .90 * smoothstep(.02, .34, chroma));
    ink = mix(ink, printColor, strip.a * .78);
    float ridge = (1. - smoothstep(0., .09, min(vFrac, 1. - vFrac))) * surfaceFacet;
    float shine = max(light.r, max(light.g, light.b));
    vec3 lit = (ink * (.28 + .68 * light) + .20 * light +
      .24 * fresnel * mix(ink, recordTint(), .4) + .20 * ridge * mix(ink, vec3(1.), .4)) * depthMod;
    float top = smoothstep(.0, .13, -world.y / viewport.y);
    float alpha = bridge * (.11 + .26 * shine + .22 * fresnel + .08 * glow + .08 * surfaceFacet + .08 * ridge) * strength;
    gl_FragColor = vec4(lit, min(.64, alpha) * (.24 + .76 * top));
  }
`;

const vinylShader = lighting + coverShader + `
  uniform vec3 ground;
  uniform float hole;
  uniform float labelRadius;
  uniform vec4 warp;
  uniform vec4 warpMorph;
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
    float groove = sin(r * 155.);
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
    float theta = atan(p.y, p.x);
    float bend = sin(3.141593 * extent);
    float angularWave = cos(warpMorph.x) * sin(2.*theta + warp.x) + sin(warpMorph.x) * sin(3.*theta - warp.y);
    float radialWave = cos(warpMorph.y) * sin(3.*theta - warp.y) + sin(warpMorph.y) * sin(4.*theta + warp.x);
    float turn = warp.z * bend * angularWave + warpMorph.z * bend;
    float warpedExtent = clamp((extent > 0. ? pow(extent, 1. + warpMorph.w * .2) : 0.) + warp.w * bend * radialWave, 0., 1.);
    vec2 dir = vec2(cos(theta + turn), sin(theta + turn));
    vec2 square = dir / max(abs(dir.x), abs(dir.y));
    vec2 mapped = mix(dir, square, .65 + .35 * cos(warpMorph.x - warpMorph.y));
    vec4 label = coverAt(.5 + .5 * warpedExtent * mapped, .13 + .13 * p.x);
    float band = smoothstep(inner - .012, inner, r) * (1. - smoothstep(outer-.012, outer, r));
    gl_FragColor = vec4(mix(vinyl, label.rgb, band * label.a * .96), 1.);
    #endif
  }
`;

const haloShader = lighting + `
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

// Physically modelled 3D double helix, glass cylinder, metallic fittings,
// real bottom SpotLight casting shadow-map shadows, and real record PointLight.
function buildHelixGeometry() {
  const vertices = [], normals = [], matUs = [], strandSides = [], indices = [];
  const coilRadius = .040, halfWidth = .0105, thickness = .0032;
  const pitch = 1 / 6, radians = 12 * Math.PI;
  const dMin = -0.06, dMax = 8.5, segments = 1280, sides = 12;
  for (const side of [1, -1]) {
    const baseVertex = vertices.length / 3;
    for (let k = 0; k <= segments; k++) {
      const d = dMin + (dMax - dMin) * (k / segments);
      const a = d * radians;
      const dAngle = 1 + side * .04 * Math.cos(a / 4);
      const angle = a + side * (.52 + .16 * Math.sin(a / 4));
      const rx = side * Math.cos(angle), rz = side * Math.sin(angle);
      const cx = coilRadius * rx, cy = -d, cz = coilRadius * rz;
      // Tangent in the direction of increasing k (downward along -Y, spiraling by dAngle):
      let tx = -coilRadius * side * Math.sin(angle) * dAngle;
      let ty = -1 / radians;
      let tz = coilRadius * side * Math.cos(angle) * dAngle;
      const tLen = Math.hypot(tx, ty, tz) || 1;
      tx /= tLen; ty /= tLen; tz /= tLen;
      // lateral = cross(radial, tangent)
      const lx = -rz * ty;
      const ly = rz * tx - rx * tz;
      const lz = rx * ty;
      for (let j = 0; j < sides; j++) {
        const theta = j * 2 * Math.PI / sides;
        const c = Math.cos(theta), s = Math.sin(theta);
        vertices.push(
          cx + rx * (thickness * s) + lx * (halfWidth * c),
          cy + ly * (halfWidth * c),
          cz + rz * (thickness * s) + lz * (halfWidth * c),
        );
        let nx = rx * (halfWidth * s) + lx * (thickness * c);
        let ny = ly * (thickness * c);
        let nz = rz * (halfWidth * s) + lz * (thickness * c);
        const nLen = Math.hypot(nx, ny, nz) || 1;
        normals.push(nx / nLen, ny / nLen, nz / nLen);
        matUs.push(a);
        strandSides.push(side);
        if (k < segments) {
          const cur = baseVertex + k * sides + j;
          const nxtJ = baseVertex + k * sides + ((j + 1) % sides);
          const below = cur + sides;
          const belowNxtJ = nxtJ + sides;
          // Outward CCW winding: (pos(k, j+1) - pos(k, j)) x (pos(k+1, j) - pos(k, j))
          indices.push(cur, nxtJ, below, nxtJ, belowNxtJ, below);
        }
      }
    }
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setIndex(indices);
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(vertices, 3));
  geometry.setAttribute('normal', new THREE.Float32BufferAttribute(normals, 3));
  geometry.setAttribute('matU', new THREE.Float32BufferAttribute(matUs, 1));
  geometry.setAttribute('strandSide', new THREE.Float32BufferAttribute(strandSides, 1));
  return {geometry, pitch, radians};
}

function createPoolAlphaTexture() {
  const w = 128, h = 128;
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  const g = c.getContext('2d');
  const img = g.createImageData(w, h);
  for (let py = 0; py < h; py++) {
    const v = 1 - py / (h - 1); // 0 at bottom lip, 1 at top
    const vy = Math.max(0, (v - .05) / .95);
    const fadeY = Math.exp(-3.4 * vy * vy) * (1 - THREE.MathUtils.smoothstep(vy, .72, 1));
    for (let px = 0; px < w; px++) {
      const u = (px / (w - 1)) * 2 - 1;
      const fadeX = 1 - THREE.MathUtils.smoothstep(Math.abs(u), .32, 1);
      const a = Math.round(255 * Math.min(1, 1.05 * fadeY * fadeX));
      const off = 4 * (py * w + px);
      img.data[off] = img.data[off + 1] = img.data[off + 2] = a;
      img.data[off + 3] = 255;
    }
  }
  g.putImageData(img, 0, 0);
  const tex = new THREE.CanvasTexture(c);
  tex.needsUpdate = true;
  return tex;
}

function createGlassFrostMaps() {
  const w = 8, h = 128;
  const makeMap = sample => {
    const c = document.createElement('canvas');
    c.width = w;
    c.height = h;
    const g = c.getContext('2d');
    const img = g.createImageData(w, h);
    for (let py = 0; py < h; py++) {
      const v = 1 - py / (h - 1);
      const frost = Math.pow(Math.max(0, 1 - v / .38), 1.8);
      const val = Math.round(255 * sample(frost));
      for (let px = 0; px < w; px++) {
        const off = 4 * (py * w + px);
        img.data[off] = img.data[off + 1] = img.data[off + 2] = val;
        img.data[off + 3] = 255;
      }
    }
    g.putImageData(img, 0, 0);
    const tex = new THREE.CanvasTexture(c);
    tex.needsUpdate = true;
    return tex;
  };
  return {
    alpha: makeMap(frost => .06 + .14 * frost),
    roughness: makeMap(frost => .08 + .50 * frost),
  };
}

function createEmitterTexture() {
  const size = 64;
  const c = document.createElement('canvas');
  c.width = c.height = size;
  const g = c.getContext('2d');
  const grad = g.createRadialGradient(size / 2, size * .56, 1, size / 2, size * .56, size * .48);
  grad.addColorStop(0, 'rgba(255,255,255,0.78)');
  grad.addColorStop(.42, 'rgba(255,255,255,0.28)');
  grad.addColorStop(1, 'rgba(255,255,255,0)');
  g.fillStyle = grad;
  g.fillRect(0, 0, size, size);
  const tex = new THREE.CanvasTexture(c);
  tex.needsUpdate = true;
  return tex;
}

function createHelix(scene) {
  const {geometry, pitch, radians} = buildHelixGeometry();
  const topClip = new THREE.Plane(new THREE.Vector3(0, -1, 0), 0);
  const botClip = new THREE.Plane(new THREE.Vector3(0, 1, 0), 0);
  const spinSpeed = 30, cycleTurns = 4; // 1:1 screw ratio: 1 pitch upward per 1 full rotation
  const MAX_CARRIES = 16, CARRY_BIN_SPAN = 5 * Math.PI;
  const white = new THREE.Color(1, 1, 1);
  const fract = x => x - Math.floor(x);
  const capturedBins = new Map();

  const carryUniforms = {
    carryOffset: {value: 0},
    carryPos: {value: Array.from({length: MAX_CARRIES}, () => new THREE.Vector3())},
    carryRgb: {value: Array.from({length: MAX_CARRIES}, () => new THREE.Color())},
  };
  const coilMat = new THREE.MeshStandardMaterial({
    color: 0xdce4ef,
    metalness: .38,
    roughness: .30,
    clippingPlanes: [topClip, botClip],
  });
  // Glue intermittent carried stream highlight directly to the physical strand vertices.
  coilMat.onBeforeCompile = shader => {
    shader.uniforms.carryOffset = carryUniforms.carryOffset;
    shader.uniforms.carryPos = carryUniforms.carryPos;
    shader.uniforms.carryRgb = carryUniforms.carryRgb;
    shader.vertexShader = shader.vertexShader
      .replace('#include <common>', '#include <common>\nattribute float matU;\nattribute float strandSide;\nvarying float vMatU;\nvarying float vStrandSide;')
      .replace('#include <begin_vertex>', '#include <begin_vertex>\nvMatU = matU;\nvStrandSide = strandSide;');
    shader.fragmentShader = shader.fragmentShader
      .replace('#include <common>', `#include <common>
uniform float carryOffset;
uniform vec3 carryPos[16];
uniform vec3 carryRgb[16];
varying float vMatU;
varying float vStrandSide;`)
      .replace('#include <emissivemap_fragment>', `#include <emissivemap_fragment>
float carryS = vMatU - carryOffset;
vec3 carried = vec3(0.0);
for (int i = 0; i < 16; i++) {
  if (carryPos[i].z > 0.5 && abs(vStrandSide - carryPos[i].y) < 0.5) {
    float w = 1.0 - smoothstep(0.38 * 3.14159265, 0.62 * 3.14159265, abs(carryS - carryPos[i].x));
    carried += w * carryRgb[i];
  }
}
totalEmissiveRadiance += carried * .55;`);
  };
  const ghostMat = new THREE.MeshBasicMaterial({
    color: 0xffffff,
    transparent: true,
    opacity: .24,
    clippingPlanes: [topClip, botClip],
  });
  const coilMesh = new THREE.Mesh(geometry, coilMat);
  coilMesh.castShadow = true;
  coilMesh.receiveShadow = true;
  coilMesh.customDepthMaterial = new THREE.MeshDepthMaterial({
    depthPacking: THREE.RGBADepthPacking,
    clippingPlanes: [topClip, botClip],
  });
  coilMesh.frustumCulled = false;

  const ghostMesh = new THREE.Mesh(geometry, ghostMat);
  ghostMesh.frustumCulled = false;

  const capGeo = new THREE.CylinderGeometry(1.06, 1.06, 1, 32, 1, false);
  const capMat = new THREE.MeshStandardMaterial({
    color: 0xaab8c8,
    metalness: .82,
    roughness: .28,
    emissive: 0x0d141c,
  });
  const topCap = new THREE.Mesh(capGeo, capMat);
  const botCap = new THREE.Mesh(capGeo, capMat);
  topCap.renderOrder = botCap.renderOrder = 2;

  const glassGeo = new THREE.CylinderGeometry(1, 1, 1, 32, 1, true);
  const glassFrost = createGlassFrostMaps();
  const glassMat = new THREE.MeshPhysicalMaterial({
    color: 0x8fb0d0,
    roughness: 1,
    roughnessMap: glassFrost.roughness,
    metalness: .02,
    clearcoat: .35,
    clearcoatRoughness: .22,
    transparent: true,
    opacity: 1,
    alphaMap: glassFrost.alpha,
    side: THREE.FrontSide,
    depthWrite: false,
  });
  const glassMesh = new THREE.Mesh(glassGeo, glassMat);
  glassMesh.receiveShadow = true;
  glassMesh.renderOrder = 2;

  const poolAlpha = createPoolAlphaTexture();
  const poolGeo = new THREE.PlaneGeometry(1.45, .36);
  poolGeo.translate(0, .18, 0);
  const poolMat = new THREE.MeshStandardMaterial({
    color: 0xffffff,
    roughness: .72,
    metalness: .02,
    alphaMap: poolAlpha,
    transparent: true,
    depthWrite: false,
    side: THREE.DoubleSide,
  });
  const poolMesh = new THREE.Mesh(poolGeo, poolMat);
  poolMesh.rotation.x = .45;
  poolMesh.receiveShadow = true;
  poolMesh.renderOrder = 2;

  const emitterTex = createEmitterTexture();
  const emitterGeo = new THREE.PlaneGeometry(.078, .085);
  const emitterMat = new THREE.MeshBasicMaterial({
    map: emitterTex,
    color: 0xffffff,
    transparent: true,
    depthWrite: false,
    blending: THREE.AdditiveBlending,
    side: THREE.DoubleSide,
  });
  const emitterMesh = new THREE.Mesh(emitterGeo, emitterMat);
  emitterMesh.renderOrder = 2;

  const spotLight = new THREE.SpotLight(0xffffff, 1, 0, .36, .62, 2);
  spotLight.castShadow = true;
  spotLight.shadow.mapSize.set(512, 512);
  spotLight.shadow.bias = -0.0005;

  const recordLight = new THREE.PointLight(0xffffff, 0, 0, 2);

  const root = new THREE.Group();
  root.add(coilMesh, ghostMesh, glassMesh, topCap, botCap, emitterMesh, poolMesh);
  scene.add(root, spotLight, spotLight.target, recordLight);

  const tmpRec = new THREE.Color();
  let lastUnit = 0;

  function update({connector, phase, viewport, camZ, discPos, radius, slotInk, activeInk, spotRgb, recordRgb}) {
    const unit = Math.max(1, connector.unit ?? connector.height);
    const H = connector.height / unit;
    const glassR = .052;
    const glassWorldR = glassR * unit;
    const cz = Math.max(glassWorldR + 6, radius * .15 + glassWorldR);
    const s = Math.max(.2, 1 - cz / camZ);

    const cx = viewport.x / 2, cy = -viewport.y / 2;
    const botY2D = -connector.top - connector.height;
    const topY2D = -connector.top;
    root.position.set(cx + (connector.x - cx) * s, cy + (botY2D - cy) * s, cz);
    root.scale.setScalar(s * unit);

    const topWorldY = cy + (topY2D - cy) * s;
    const botWorldY = root.position.y;
    const capH = Math.min(7, connector.height * .048) / unit;
    topClip.constant = topWorldY - .2 * capH * s * unit;
    botClip.constant = -(botWorldY + .2 * capH * s * unit);

    // True 1:1 screw motion: helix spins around Y AND physically climbs 1 pitch per turn.
    const screwAngle = phase * spinSpeed;
    const totalTurns = screwAngle / (2 * Math.PI);
    const wrappedTurns = ((totalTurns % cycleTurns) + cycleTurns) % cycleTurns;
    const wrappedCycles = Math.floor(totalTurns / cycleTurns);
    carryUniforms.carryOffset.value = -wrappedCycles * cycleTurns * 2 * Math.PI;

    const sTop = screwAngle, sBot = H * radians + screwAngle;
    const minBin = Math.floor((sTop - .65 * Math.PI) / CARRY_BIN_SPAN);
    const maxBin = Math.floor((sBot + .65 * Math.PI) / CARRY_BIN_SPAN);
    for (const bin of capturedBins.keys()) {
      if (bin < minBin - 1 || bin > maxBin + 2) capturedBins.delete(bin);
    }
    for (let bin = minBin; bin <= maxBin; bin++) {
      if (capturedBins.has(bin)) continue;
      const h1 = fract(Math.sin(bin * 127.1 + 311.7) * 43758.5453);
      if (h1 <= .45) {
        capturedBins.set(bin, null);
      } else {
        const h2 = fract(Math.sin(bin * 269.5 + 183.3) * 43758.5453);
        const h3 = fract(Math.sin(bin * 419.2 + 371.9) * 43758.5453);
        capturedBins.set(bin, {
          center: (bin + .18 + .64 * h2) * CARRY_BIN_SPAN,
          side: h3 < .5 ? 1 : -1,
          color: slotInk.clone().lerp(white, .18).convertSRGBToLinear(),
        });
      }
    }
    let idx = 0;
    for (const entry of capturedBins.values()) {
      if (!entry) continue;
      if (idx >= MAX_CARRIES) break;
      carryUniforms.carryPos.value[idx].set(entry.center, entry.side, 1);
      carryUniforms.carryRgb.value[idx].copy(entry.color);
      idx++;
    }
    for (let k = idx; k < MAX_CARRIES; k++) carryUniforms.carryPos.value[k].set(0, 0, 0);

    coilMesh.position.set(0, H + wrappedTurns * pitch, 0);
    coilMesh.rotation.y = -screwAngle;

    if (connector.activeX != null) {
      ghostMesh.visible = true;
      ghostMesh.position.set((connector.activeX - connector.x) / unit, H + wrappedTurns * pitch, 0);
      ghostMesh.rotation.y = -screwAngle;
      ghostMat.color.copy(activeInk).convertSRGBToLinear();
    } else {
      ghostMesh.visible = false;
    }

    glassMesh.scale.set(glassR, Math.max(.05, H - 1.5 * capH), glassR);
    glassMesh.position.set(0, H / 2, 0);
    glassMesh.visible = H > 1.6 * capH;

    topCap.scale.set(glassR, capH, glassR);
    topCap.position.set(0, H - .5 * capH, 0);
    botCap.scale.set(glassR, capH, glassR);
    botCap.position.set(0, .5 * capH, 0);

    emitterMesh.scale.set(1, Math.min(1, H), 1);
    emitterMesh.position.set(0, Math.max(capH + .014, .06 * Math.min(1, H)), .028);
    emitterMat.color.copy(spotRgb).convertSRGBToLinear();

    poolMesh.position.set(0, H - .010, .056);

    const worldScale = s * unit;
    root.updateMatrixWorld(true);
    spotLight.position.set(
      root.position.x - .048 * worldScale,
      root.position.y - .42 * worldScale,
      root.position.z + .165 * worldScale,
    );
    spotLight.target.position.set(
      root.position.x + .012 * worldScale,
      root.position.y + 1.24 * worldScale,
      root.position.z + .025 * worldScale,
    );
    spotLight.target.updateMatrixWorld();
    spotLight.color.copy(spotRgb).convertSRGBToLinear();
    spotLight.distance = 10 * worldScale;
    spotLight.intensity = 12.6 * worldScale * worldScale;
    if (Math.abs(worldScale - lastUnit) > .5) {
      lastUnit = worldScale;
      spotLight.shadow.camera.near = Math.max(1, .28 * worldScale);
      spotLight.shadow.camera.far = spotLight.distance;
      spotLight.shadow.normalBias = Math.max(.2, .002 * worldScale);
      spotLight.shadow.camera.updateProjectionMatrix();
    }

    tmpRec.copy(recordRgb).convertSRGBToLinear();
    recordLight.color.copy(tmpRec);
    recordLight.position.set(discPos.x, discPos.y, Math.max(12, radius * .22));
    recordLight.distance = 4.2 * worldScale;
    recordLight.intensity = .16 * worldScale * worldScale;
  }

  function dispose() {
    geometry.dispose();
    coilMat.dispose();
    coilMesh.customDepthMaterial.dispose();
    ghostMat.dispose();
    capGeo.dispose();
    capMat.dispose();
    glassGeo.dispose();
    glassMat.dispose();
    glassFrost.alpha.dispose();
    glassFrost.roughness.dispose();
    poolGeo.dispose();
    poolMat.dispose();
    poolAlpha.dispose();
    emitterGeo.dispose();
    emitterMat.dispose();
    emitterTex.dispose();
    spotLight.shadow.map?.dispose();
  }

  return {update, dispose};
}

export function createWaves(canvas, steps, repaint) {
  const renderer = new THREE.WebGLRenderer({
    canvas, alpha: true, premultipliedAlpha: false,
  });
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.localClippingEnabled = true;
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
    beamColor: {value: new THREE.Vector2(.5, .5)},
    warp: {value: new THREE.Vector4()}, warpMorph: {value: new THREE.Vector4()}, labelRadius: {value: 0},
    ground: {value: color('--canvas').convertLinearToSRGB()},
    art: {value: null}, previousArt: {value: null}, progress: {value: 1},
    strength: {value: 1}, glow: {value: 0},
    widths: {value: new Float32Array(rows)}, radii: {value: radii}, accent: {value: new THREE.Vector2()},
    surfaceBands: {value: new Float32Array(rows)}, surfaceClosed: {value: 0},
    surfaceFacet: {value: 0}, surfaceWave: {value: new THREE.Vector2()}, strandWeight: {value: 1},
  };
  const surfaceGeometry = new THREE.BufferGeometry();
  const sVerts = [], sIndices = [];
  for (let b = 0; b < rows; b++) {
    for (let k = 0; k <= steps; k++) {
      const v = (b * columns + k) * 2;
      sVerts.push(k, b, 0, k, b, 1);
      if (k < steps) sIndices.push(v, v + 1, v + 2, v + 2, v + 1, v + 3);
    }
  }
  surfaceGeometry.setIndex(sIndices);
  surfaceGeometry.setAttribute('position', new THREE.Float32BufferAttribute(sVerts, 3));
  const surfaceMesh = new THREE.Mesh(surfaceGeometry, new THREE.ShaderMaterial({
    uniforms, vertexShader: surfaceVertexShader, fragmentShader: surfaceFragmentShader,
    transparent: true, depthWrite: false, depthTest: true, side: THREE.DoubleSide,
  }));
  surfaceMesh.frustumCulled = false;
  surfaceMesh.renderOrder = 0;
  // Write coverage to the transparent canvas. The depth buffer picks the
  // front surface at crossings, independent of the order of the strips.
  const mesh = new THREE.Mesh(geometry, new THREE.ShaderMaterial({
    uniforms, vertexShader, fragmentShader, side: THREE.DoubleSide,
  }));
  mesh.frustumCulled = false;
  mesh.renderOrder = 1;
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
  }), 20);
  copies.frustumCulled = false;
  const pose = new THREE.Matrix4(), tint = new THREE.Color();
  const rotation = new THREE.Quaternion(), scale = new THREE.Vector3();
  copies.setColorAt(0, tint);
  const halo = new THREE.Mesh(new THREE.CircleGeometry(1.82, 80), new THREE.ShaderMaterial({
    uniforms, fragmentShader: haloShader, vertexShader: discVertex, depthWrite: false,
  }));
  halo.renderOrder = -1;
  scene.add(halo, surfaceMesh, mesh, disc, copies);
  const helix = createHelix(scene);
  const streamInk = new THREE.Color(), activeInk = new THREE.Color();
  const spotTint = new THREE.Color(), recTint = new THREE.Color();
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
    uniforms.progress.value = start ? 0 : 1;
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
    render({width, height}, {x, y, radius, label, hole}, phase, {hue, beams, beamColor, warp, warpMorph, strength, widths, braid, facet, surfaceBands, surfaceClosed, surfaceFacet, surfaceWave, strandWeight}, fill, moving, connector, echoes) {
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
      if (warpMorph) uniforms.warpMorph.value.fromArray(warpMorph);
      else uniforms.warpMorph.value.set(0, 0, 0, 0);
      beams.forEach((beam, i) => uniforms.beams.value[i].fromArray(beam));
      if (beamColor) uniforms.beamColor.value.fromArray(beamColor);
      else uniforms.beamColor.value.set(.5, .5);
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
      // Contacts move the records as well as projected strands and mesh surfaces.
      // Restore world coordinates before computing texture lengths and normals.
      const records = typeof echoes === 'function' ? echoes(centers, radii, surfaceBands, surfaceClosed) : echoes;
      for (let i = 0; i < rows; ++i) {
        let distance = 0;
        for (let k = 0, j = i * columns * 4; k < columns; ++k, j += 4) {
          const scale = 1 - centers[j+2]/camera.position.z;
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
      const {slot, active} = connector;
      const now = performance.now();
      if (slot !== streamSlot) {
        fromStream.copy(streamSlot == null ? streams[slot] : streamInk);
        streamSlot = slot;
        streamChanged = now;
      }
      streamInk.lerpColors(fromStream, streams[slot], THREE.MathUtils.smoothstep(now - streamChanged, 0, 450));
      activeInk.copy(streams[active]);
      lines.needsUpdate = true;
      const progress = start && moving ? Math.min(1, (performance.now() - start) / 3600) : 1;
      if (progress === 1) start = 0;
      uniforms.progress.value = progress;
      const mix = THREE.MathUtils.smoothstep(progress, .13, .87);
      uniforms.glow.value = THREE.MathUtils.lerp(fromGlow, Number(hasCover), mix);
      toColors.forEach((c, i) => uniforms.colors.value[i].lerpColors(fromColors[i], c, mix)
        .offsetHSL(hue / 360, 0, 0));
      spotTint.copy(streamInk).lerp(uniforms.colors.value[3], .88 * uniforms.glow.value);
      recTint.copy(uniforms.colors.value[1]).lerp(uniforms.colors.value[2], .5);
      helix.update({
        connector,
        phase,
        viewport: size,
        camZ: camera.position.z,
        discPos: disc.position,
        radius,
        slotInk: streams[slot],
        activeInk,
        spotRgb: spotTint,
        recordRgb: recTint,
      });
      uniforms.phase.value = phase;
      uniforms.widths.value.set(widths);
      uniforms.accent.value.set(Number(braid), Number(facet));
      uniforms.strength.value = strength;
      if (surfaceBands) uniforms.surfaceBands.value.set(surfaceBands);
      else uniforms.surfaceBands.value.fill(0);
      uniforms.surfaceClosed.value = surfaceClosed ?? 0;
      uniforms.surfaceFacet.value = surfaceFacet ?? 0;
      if (surfaceWave) uniforms.surfaceWave.value.fromArray(surfaceWave);
      else uniforms.surfaceWave.value.set(0, 0);
      uniforms.strandWeight.value = strandWeight ?? 1;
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
      helix.dispose();
      for (const object of [surfaceMesh, mesh, disc, copies, halo]) {
        object.geometry.dispose();
        object.material.dispose();
      }
      renderer.dispose();
    },
  };
}
