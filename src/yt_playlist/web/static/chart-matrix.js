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

// The ordered rows and measured crossings are fixed for this mount. Compute
// density once, then recolor the bitmap only when the theme changes.
function createLikenessMatrix(canvas, nodes, edgeAt) {
  const extent = 600, start = 28, size = extent - start * 2;
  const count = nodes.length;
  const maxLikes = Math.max(1, ...nodes.map(node => node.likes));
  const view = {span: count, x: 0, y: 0, row: -1, col: -1};
  let drag = null, image, colors, pattern;
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
  const weights = new Float64Array(count * count);
  for (let row = 0; row < count; row++) {
    for (let col = 0; col < count; col++) {
      const edge = edgeAt(row, col);
      if (edge) weights[row * count + col] = edge.likeness * edge.support;
    }
  }
  const heat = tasteLikedClusterHeat(weights, count);

  function palette() {
    const style = getComputedStyle(canvas);
    colors = {accent: style.color, base: style.backgroundColor,
      low: style.getPropertyValue('--surface-raised').trim(),
      neutral: style.getPropertyValue('--edge').trim(),
      same: style.getPropertyValue('--taste-heatmap-same').trim(),
      warm: style.getPropertyValue('--fire-orange-hot').trim(),
      highlight: style.getPropertyValue('--p-orange-400').trim(),
      text: style.getPropertyValue('--text').trim(),
      border: style.getPropertyValue('--border-strong').trim()};
    // One pixel per pair. Zoom and pan reuse this bitmap; there are no per-cell
    // DOM nodes for Alpine to observe, remove, or compare against new nodes.
    image = document.createElement('canvas');
    image.width = image.height = count;
    const context = image.getContext('2d');
    const resolveRgba = (cssColor) => {
      const scratch = document.createElement('canvas');
      scratch.width = scratch.height = 1;
      const ctx = scratch.getContext('2d');
      ctx.fillStyle = cssColor || 'transparent';
      ctx.fillRect(0, 0, 1, 1);
      return ctx.getImageData(0, 0, 1, 1).data;
    };
    const sameC = resolveRgba(colors.same);
    const neutralC = resolveRgba(colors.neutral);
    const lowC = resolveRgba(colors.low);
    const warmC = resolveRgba(colors.warm);
    const hiC = resolveRgba(colors.highlight);
    const mixChan = (a, b, t) => a * t + b * (1 - t);
    const img = context.createImageData(count, count);
    const px = img.data;
    for (let row = 0; row < count; row++) {
      for (let col = 0; col < count; col++) {
        const edge = edgeAt(row, col);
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
    brush.fillStyle = colors.base;
    brush.fillRect(0, 0, 10, 10);
    brush.strokeStyle = colors.border;
    brush.globalAlpha = .3;
    brush.beginPath();
    brush.moveTo(-1, 1); brush.lineTo(1, -1);
    brush.moveTo(0, 10); brush.lineTo(10, 0);
    brush.moveTo(9, 11); brush.lineTo(11, 9);
    brush.stroke();
    pattern = canvas.getContext('2d').createPattern(tile, 'repeat');
  }

  function draw() {
    const pixels = Math.round(canvas.getBoundingClientRect().width * devicePixelRatio);
    if (!pixels) return;
    if (canvas.width !== pixels) canvas.width = canvas.height = pixels;
    const context = canvas.getContext('2d');
    context.setTransform(pixels / extent, 0, 0, pixels / extent, 0, 0);
    context.clearRect(0, 0, extent, extent);
    context.fillStyle = pattern;
    context.fillRect(start, start, size, size);
    context.imageSmoothingEnabled = false;
    context.drawImage(image, view.x, view.y, view.span, view.span, start, start, size, size);
    const step = size / view.span;
    context.fillStyle = colors.accent;
    for (const [axis, offset] of [['row', view.y], ['col', view.x]]) {
      for (let index = Math.floor(offset); index < Math.min(count, offset + view.span); index++) {
        const from = Math.max(start, start + (index - offset) * step);
        const to = Math.min(start + size, start + (index + 1 - offset) * step);
        const length = 18 * nodes[index].likes / maxLikes;
        if (axis === 'row') context.fillRect(start - 5 - length, from, length, to - from);
        else context.fillRect(from, start - 5 - length, to - from, length);
      }
    }
    context.save();
    context.beginPath(); context.rect(start, start, size, size); context.clip();
    context.strokeStyle = colors.text;
    context.lineWidth = 1;
    context.strokeRect(start, start + (view.row - view.y) * step, size, step);
    context.strokeRect(start + (view.col - view.x) * step, start, step, size);
    context.restore();
    canvas.dataset.firstRow = view.y;
    canvas.dataset.firstCol = view.x;
  }

  function point(event) {
    const box = canvas.getBoundingClientRect();
    return {x: (event.clientX - box.left) * extent / box.width,
      y: (event.clientY - box.top) * extent / box.height};
  }
  function center() {
    const limit = count - view.span;
    view.x = clamp(view.col + .5 - view.span / 2, 0, limit);
    view.y = clamp(view.row + .5 - view.span / 2, 0, limit);
  }

  function select(row, col, reveal) {
    view.row = row;
    view.col = col;
    const outside = row < view.y || row + 1 > view.y + view.span ||
      col < view.x || col + 1 > view.x + view.span;
    if (reveal === 'center' || (reveal === 'nearest' && outside)) center();
    paint.request();
  }

  function zoom(factor) {
    view.span = clamp(view.span * factor, Math.min(4, count), count);
    canvas.dataset.visibleGroups = view.span;
    center();
    paint.request();
    return view.span;
  }

  function pointer(event) {
    const p = point(event);
    if (drag) {
      const limit = count - view.span;
      view.x = clamp(drag.x - (p.x - drag.p.x) * view.span / size, 0, limit);
      view.y = clamp(drag.y - (p.y - drag.p.y) * view.span / size, 0, limit);
      paint.request();
    } else if (p.x >= start && p.x < start + size && p.y >= start && p.y < start + size) {
      return [Math.floor(view.y + (p.y - start) * view.span / size),
        Math.floor(view.x + (p.x - start) * view.span / size)];
    }
  }

  function beginDrag(event) {
    canvas.focus({preventScroll: true});
    drag = {p: point(event), x: view.x, y: view.y};
    canvas.setPointerCapture(event.pointerId);
  }

  canvas.dataset.groupIds = JSON.stringify(nodes.map(node => node.id));
  canvas.dataset.groupCount = canvas.dataset.visibleGroups = count;
  palette();
  const paint = watchChartCanvas([canvas], draw, palette);
  return {
    get row() { return view.row; },
    get col() { return view.col; },
    select, zoom, pointer, beginDrag, endDrag() { drag = null; }, draw, destroy: paint.destroy,
  };
}
