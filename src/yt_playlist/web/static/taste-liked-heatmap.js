// Current likes and measured Library group crossings only. Missing crossings
// stay unknown. Ordering arranges supported relationships for display; it does
// not create music groups or infer distances where there is no comparison.
function tasteLikedClusterHeat(weights, count) {
  // A seven-group neighborhood follows the data, not screen pixels. Compute
  // once after ordering so zoom/pan cannot invent or move a hot area.
  const radius = 3, stride = count + 1;
  const sums = new Float64Array(stride * stride), counts = new Float64Array(sums.length);
  for (let row = 0; row < count; row++) {
    for (let col = 0; col < count; col++) {
      const at = (row + 1) * stride + col + 1;
      const value = row === col ? 0 : weights[row * count + col];
      sums[at] = value + sums[at - 1] + sums[at - stride] - sums[at - stride - 1];
      counts[at] = Number(value > 0) + counts[at - 1] + counts[at - stride] - counts[at - stride - 1];
    }
  }
  const rectangle = (grid, top, left, bottom, right) =>
    grid[bottom * stride + right] - grid[top * stride + right] -
    grid[bottom * stride + left] + grid[top * stride + left];
  const density = new Float64Array(count * count), coverage = new Float64Array(density.length);
  let peak = 0;
  for (let row = 0; row < count; row++) {
    for (let col = 0; col < count; col++) {
      const at = row * count + col;
      if (row === col || weights[at] <= 0) continue;
      const top = Math.max(0, row - radius), bottom = Math.min(count, row + radius + 1);
      const left = Math.max(0, col - radius), right = Math.min(count, col + radius + 1);
      const diagonal = Math.max(0, Math.min(bottom, right) - Math.max(top, left));
      const mirrored = col >= top && col < bottom && row >= left && row < right;
      // Neither this pair nor its symmetric copy supplies evidence of a
      // cluster around itself. The diagonal supplies no relationship signal.
      const copies = 1 + Number(mirrored);
      const area = (bottom - top) * (right - left) - diagonal - copies;
      if (area <= 0) continue;
      density[at] = Math.max(0, rectangle(sums, top, left, bottom, right) - copies * weights[at]) / area;
      coverage[at] = Math.max(0, rectangle(counts, top, left, bottom, right) - copies) / area;
      peak = Math.max(peak, density[at]);
    }
  }
  const smooth = value => {
    const bounded = Math.max(0, Math.min(1, value));
    return bounded * bounded * (3 - 2 * bounded);
  };
  // Lower the density cutoff, not the neighborhood size: moderately dense
  // regions receive orange without spreading a hotspot into nearby cells.
  // Start at 5% of peak supported density and reach full heat at 10%; these
  // thresholds keep orange secondary in the Library. Coverage still requires
  // occupied neighborhoods, so scattered pairs cannot supply their own heat.
  return density.map((value, index) => peak > 0
    ? smooth((value / peak - .05) / .05) * smooth((coverage[index] - .15) / .5) : 0);
}

function tasteLikedHeatmap() {
  const extent = 600, start = 28, size = extent - start * 2;
  const chart = {nodes: [], links: new Map(), canvas: null, image: null, frame: null,
    span: 0, x: 0, y: 0, row: -1, col: -1, drag: null};
  const pair = (a, b) => `${Math.min(a, b)}:${Math.max(a, b)}`;
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
  const strength = edge => edge ? edge.likeness * edge.support : 0;
  const percent = value => (100 * value).toLocaleString(undefined, {maximumFractionDigits: 1}) + '%';

  function ordered(nodes) {
    // Join the strongest supported blocks across the whole graph, rather than
    // following one high-scoring neighbor of the last item. Uncompared groups
    // remain present; a missing link supplies no attraction, not a distance.
    const blocks = new Map(nodes.map(node => [node.id, [node]]));
    const owners = new Map(nodes.map(node => [node.id, node.id]));
    const edges = [...chart.links.values()].sort((a, b) => strength(b) - strength(a) ||
      b.likeness - a.likeness || a.a - b.a || a.b - b.b);
    for (const edge of edges) {
      const a = owners.get(edge.a), b = owners.get(edge.b);
      if (a === b) continue;
      const left = blocks.get(a), right = blocks.get(b);
      const options = [[left, right], [[...left].reverse(), right],
        [left, [...right].reverse()], [[...left].reverse(), [...right].reverse()]];
      options.sort((x, y) => strength(chart.links.get(pair(y[0].at(-1).id, y[1][0].id))) -
        strength(chart.links.get(pair(x[0].at(-1).id, x[1][0].id))));
      const merged = options[0].flat();
      blocks.set(a, merged);
      blocks.delete(b);
      for (const node of merged) owners.set(node.id, a);
    }
    return [...blocks.values()].sort((a, b) => Math.max(...b.map(n => n.likes)) -
      Math.max(...a.map(n => n.likes)) || a[0].id - b[0].id).flat();
  }

  function palette() {
    const style = getComputedStyle(chart.canvas);
    chart.colors = {accent: style.color, base: style.backgroundColor,
      low: style.getPropertyValue('--surface-raised').trim(),
      neutral: style.getPropertyValue('--edge').trim(),
      same: style.getPropertyValue('--taste-heatmap-same').trim(),
      warm: style.getPropertyValue('--fire-orange-hot').trim(),
      highlight: style.getPropertyValue('--p-orange-400').trim(),
      text: style.getPropertyValue('--text').trim(),
      border: style.getPropertyValue('--border-strong').trim()};
    // One pixel per pair. Zoom and pan reuse this bitmap; there are no per-cell
    // DOM nodes for Alpine to observe, remove, or compare against new nodes.
    chart.image = document.createElement('canvas');
    chart.image.width = chart.image.height = chart.nodes.length;
    const context = chart.image.getContext('2d');
    const count = chart.nodes.length;
    const weights = new Float64Array(count * count);
    for (let row = 0; row < count; row++) {
      for (let col = 0; col < count; col++) {
        if (row !== col) weights[row * count + col] = strength(chart.links.get(pair(chart.nodes[row].id, chart.nodes[col].id)));
      }
    }
    const heat = tasteLikedClusterHeat(weights, count);
    const resolveRgba = (cssColor) => {
      const scratch = document.createElement('canvas');
      scratch.width = scratch.height = 1;
      const ctx = scratch.getContext('2d');
      ctx.fillStyle = cssColor || 'transparent';
      ctx.fillRect(0, 0, 1, 1);
      return ctx.getImageData(0, 0, 1, 1).data;
    };
    const sameC = resolveRgba(chart.colors.same);
    const neutralC = resolveRgba(chart.colors.neutral);
    const lowC = resolveRgba(chart.colors.low);
    const warmC = resolveRgba(chart.colors.warm);
    const hiC = resolveRgba(chart.colors.highlight);
    const mixChan = (a, b, t) => a * t + b * (1 - t);
    const img = context.createImageData(count, count);
    const px = img.data;
    for (let row = 0; row < count; row++) {
      for (let col = 0; col < count; col++) {
        const edge = chart.links.get(pair(chart.nodes[row].id, chart.nodes[col].id));
        if (row !== col && !edge) continue;
        const offset = (row * count + col) * 4;
        if (row === col) {
          px[offset] = sameC[0]; px[offset + 1] = sameC[1]; px[offset + 2] = sameC[2]; px[offset + 3] = sameC[3];
          continue;
        }
        // Preserve the quiet gray resemblance field. Only local concentration
        // adds orange: a high individual score is not itself a hot area. Leave
        // missing cells transparent so heat never invents a measured crossing.
        const tLike = edge.likeness;
        const tSup = Math.sqrt(clamp(edge.support, 0, 1));
        const warmth = heat[row * count + col];
        for (let c = 0; c < 4; c++) {
          const neutral = mixChan(neutralC[c], lowC[c], tLike);
          const gray = mixChan(neutral, lowC[c], tSup);
          const orange = mixChan(hiC[c], warmC[c], warmth);
          px[offset + c] = Math.round(mixChan(orange, gray, warmth));
        }
      }
    }
    context.putImageData(img, 0, 0);
    const tile = document.createElement('canvas');
    tile.width = tile.height = 10;
    const brush = tile.getContext('2d');
    brush.fillStyle = chart.colors.base;
    brush.fillRect(0, 0, 10, 10);
    brush.strokeStyle = chart.colors.border;
    brush.globalAlpha = .3;
    brush.beginPath();
    brush.moveTo(-1, 1); brush.lineTo(1, -1);
    brush.moveTo(0, 10); brush.lineTo(10, 0);
    brush.moveTo(9, 11); brush.lineTo(11, 9);
    brush.stroke();
    chart.pattern = chart.canvas.getContext('2d').createPattern(tile, 'repeat');
  }

  function draw() {
    const canvas = chart.canvas;
    const pixels = Math.round(canvas.getBoundingClientRect().width * devicePixelRatio);
    if (!pixels) return;
    if (canvas.width !== pixels) canvas.width = canvas.height = pixels;
    const context = canvas.getContext('2d');
    context.setTransform(pixels / extent, 0, 0, pixels / extent, 0, 0);
    context.clearRect(0, 0, extent, extent);
    context.fillStyle = chart.pattern;
    context.fillRect(start, start, size, size);
    context.imageSmoothingEnabled = false;
    context.drawImage(chart.image, chart.x, chart.y, chart.span, chart.span, start, start, size, size);
    const step = size / chart.span;
    const maximum = chart.maxLikes;
    context.fillStyle = chart.colors.accent;
    for (const [axis, offset] of [['row', chart.y], ['col', chart.x]]) {
      for (let index = Math.floor(offset); index < Math.min(chart.nodes.length, offset + chart.span); index++) {
        const from = Math.max(start, start + (index - offset) * step);
        const to = Math.min(start + size, start + (index + 1 - offset) * step);
        const length = 18 * chart.nodes[index].likes / maximum;
        if (axis === 'row') context.fillRect(start - 5 - length, from, length, to - from);
        else context.fillRect(from, start - 5 - length, to - from, length);
      }
    }
    context.save();
    context.beginPath(); context.rect(start, start, size, size); context.clip();
    context.strokeStyle = chart.colors.text;
    context.lineWidth = 1;
    context.strokeRect(start, start + (chart.row - chart.y) * step, size, step);
    context.strokeRect(start + (chart.col - chart.x) * step, start, step, size);
    context.restore();
    canvas.dataset.firstRow = chart.y;
    canvas.dataset.firstCol = chart.x;
  }

  function redraw() {
    if (chart.frame !== null) return;
    chart.frame = requestAnimationFrame(() => { chart.frame = null; draw(); });
  }

  function point(event) {
    const box = chart.canvas.getBoundingClientRect();
    return {x: (event.clientX - box.left) * extent / box.width,
      y: (event.clientY - box.top) * extent / box.height};
  }

  return {
    selectedId: null, selectedName: '', selectedLikes: 0,
    comparisonId: null, comparisonName: '', comparisonLikes: 0, comparisonText: '',
    comparisons: [], zoomed: false, canZoomIn: false,
    init() {
      const source = this.$el.querySelector('[data-taste-liked-heatmap]');
      if (!source) return;
      const data = JSON.parse(source.textContent);
      const nodes = data.nodes.filter(node => node.likes > 0);
      if (!nodes.length) return;
      const ids = new Set(nodes.map(node => node.id));
      for (const [a, b, likeness, support] of data.edges) {
        if (ids.has(a) && ids.has(b) && a !== b && support > 0)
          chart.links.set(pair(a, b), {a, b, likeness: clamp(likeness, 0, 1), support});
      }
      chart.nodes = ordered(nodes);
      chart.maxLikes = Math.max(1, ...chart.nodes.map(node => node.likes));
      chart.span = chart.nodes.length;
      chart.canvas = this.$refs.heatmap;
      chart.canvas.dataset.groupIds = JSON.stringify(chart.nodes.map(node => node.id));
      palette();
      const first = chart.nodes.findIndex(node => node.id === [...nodes].sort((a, b) => b.likes - a.likes || a.id - b.id)[0].id);
      this.setPair(first, first);
      this.updateZoom();
      draw();
      chart.resize = new ResizeObserver(redraw);
      chart.resize.observe(chart.canvas);
      chart.theme = new MutationObserver(() => { palette(); redraw(); });
      chart.theme.observe(document.documentElement, {attributes: true, attributeFilter: ['class']});
      chart.canvas.dataset.layoutReady = 'true';
    },
    setPair(row, col) {
      if (chart.row === row && chart.col === col) return;
      const changedGroup = chart.row !== row;
      chart.row = row; chart.col = col;
      const left = chart.nodes[row], right = chart.nodes[col];
      this.selectedId = left.id; this.selectedName = left.name; this.selectedLikes = left.likes;
      this.comparisonId = right.id; this.comparisonName = right.name; this.comparisonLikes = right.likes;
      const edge = chart.links.get(pair(left.id, right.id));
      this.comparisonText = row === col ? 'Same music group' : edge
        ? `Resemblance: ${percent(edge.likeness)}` : 'No comparison recorded';
      if (changedGroup) this.comparisons = chart.nodes.filter(node => node.id !== left.id)
        .map(node => ({...node, edge: chart.links.get(pair(left.id, node.id))})).filter(node => node.edge)
        .sort((a, b) => strength(b.edge) - strength(a.edge) || b.likes - a.likes || a.id - b.id)
        .map(node => ({id: node.id, name: node.name, likes: node.likes,
          score: percent(node.edge.likeness),
          fill: `${100 * node.edge.likeness}%`, opacity: Math.sqrt(clamp(node.edge.support, 0, 1))}));
      chart.canvas.setAttribute('aria-label', `${left.name}, ${left.likes} liked songs. ${right.name}, ` +
        `${right.likes} liked songs. ${this.comparisonText}. Use arrow keys to explore comparisons.`);
      redraw();
    },
    compareTo(id) {
      const index = chart.nodes.findIndex(node => node.id === id);
      if (index < 0) return;
      this.setPair(chart.row, index);
      if (this.zoomed) this.centerSelection();
    },
    updateZoom() {
      this.zoomed = chart.span < chart.nodes.length;
      this.canZoomIn = chart.span > Math.min(4, chart.nodes.length);
      chart.canvas.dataset.visibleGroups = chart.span;
      chart.canvas.dataset.groupCount = chart.nodes.length;
    },
    centerSelection() {
      const limit = chart.nodes.length - chart.span;
      chart.x = clamp(chart.col + .5 - chart.span / 2, 0, limit);
      chart.y = clamp(chart.row + .5 - chart.span / 2, 0, limit);
      redraw();
    },
    zoom(factor) {
      chart.span = clamp(chart.span * factor, Math.min(4, chart.nodes.length), chart.nodes.length);
      this.updateZoom(); this.centerSelection();
    },
    showAll() {
      chart.span = chart.nodes.length; chart.x = chart.y = 0;
      this.updateZoom(); redraw();
    },
    key(event) {
      const delta = {ArrowDown: [1, 0], ArrowUp: [-1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1]}[event.key];
      if (!delta) return;
      event.preventDefault();
      this.setPair(clamp(chart.row + delta[0], 0, chart.nodes.length - 1),
        clamp(chart.col + delta[1], 0, chart.nodes.length - 1));
      if (chart.row < chart.y || chart.row + 1 > chart.y + chart.span ||
          chart.col < chart.x || chart.col + 1 > chart.x + chart.span) this.centerSelection();
    },
    pointer(event) {
      const p = point(event);
      if (chart.drag) {
        const limit = chart.nodes.length - chart.span;
        chart.x = clamp(chart.drag.x - (p.x - chart.drag.p.x) * chart.span / size, 0, limit);
        chart.y = clamp(chart.drag.y - (p.y - chart.drag.p.y) * chart.span / size, 0, limit);
        redraw();
      } else if (p.x >= start && p.x < start + size && p.y >= start && p.y < start + size) {
        this.setPair(Math.floor(chart.y + (p.y - start) * chart.span / size),
          Math.floor(chart.x + (p.x - start) * chart.span / size));
      }
    },
    beginDrag(event) {
      if (event.button !== 0) return;
      event.preventDefault(); this.pointer(event);
      chart.canvas.focus({preventScroll: true});
      chart.drag = {p: point(event), x: chart.x, y: chart.y};
      chart.canvas.setPointerCapture(event.pointerId);
    },
    endDrag() { chart.drag = null; },
    destroy() {
      if (chart.frame !== null) cancelAnimationFrame(chart.frame);
      chart.resize?.disconnect(); chart.theme?.disconnect();
    },
  };
}
