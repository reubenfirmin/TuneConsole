// Current likes and measured Library group crossings only. Missing crossings
// stay unknown. Ordering arranges supported relationships for display; it does
// not create music groups or infer distances where there is no comparison.
function tasteLikedHeatmap() {
  const links = new Map();
  let groups, matrix;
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
    const edges = [...links.values()].sort((a, b) => strength(b) - strength(a) ||
      b.likeness - a.likeness || a.a - b.a || a.b - b.b);
    for (const edge of edges) {
      const a = owners.get(edge.a), b = owners.get(edge.b);
      if (a === b) continue;
      const left = blocks.get(a), right = blocks.get(b);
      const options = [[left, right], [[...left].reverse(), right],
        [left, [...right].reverse()], [[...left].reverse(), [...right].reverse()]];
      options.sort((x, y) => strength(links.get(pair(y[0].at(-1).id, y[1][0].id))) -
        strength(links.get(pair(x[0].at(-1).id, x[1][0].id))));
      const merged = options[0].flat();
      blocks.set(a, merged);
      blocks.delete(b);
      for (const node of merged) owners.set(node.id, a);
    }
    return [...blocks.values()].sort((a, b) => Math.max(...b.map(n => n.likes)) -
      Math.max(...a.map(n => n.likes)) || a[0].id - b[0].id).flat();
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
          links.set(pair(a, b), {a, b, likeness: clamp(likeness, 0, 1), support});
      }
      groups = ordered(nodes);
      matrix = createLikenessMatrix(this.$refs.heatmap, groups,
        (row, col) => links.get(pair(groups[row].id, groups[col].id)));
      const mostLiked = [...nodes].sort((a, b) => b.likes - a.likes || a.id - b.id)[0];
      const first = groups.indexOf(mostLiked);
      this.setPair(first, first);
      this.canZoomIn = groups.length > 4;
      matrix.draw();
      this.$refs.heatmap.dataset.layoutReady = 'true';
    },
    setPair(row, col, reveal) {
      if (!reveal && matrix.row === row && matrix.col === col) return;
      const changedGroup = matrix.row !== row;
      matrix.select(row, col, reveal);
      const left = groups[row], right = groups[col];
      this.selectedId = left.id; this.selectedName = left.name; this.selectedLikes = left.likes;
      this.comparisonId = right.id; this.comparisonName = right.name; this.comparisonLikes = right.likes;
      const edge = links.get(pair(left.id, right.id));
      this.comparisonText = row === col ? 'Same music group' : edge
        ? `Resemblance: ${percent(edge.likeness)}` : 'No comparison recorded';
      if (changedGroup) this.comparisons = groups.filter(node => node.id !== left.id)
        .map(node => ({...node, edge: links.get(pair(left.id, node.id))})).filter(node => node.edge)
        .sort((a, b) => strength(b.edge) - strength(a.edge) || b.likes - a.likes || a.id - b.id)
        .map(node => ({id: node.id, name: node.name, likes: node.likes,
          score: percent(node.edge.likeness),
          fill: `${100 * node.edge.likeness}%`, opacity: Math.sqrt(clamp(node.edge.support, 0, 1))}));
      this.$refs.heatmap.setAttribute('aria-label', `${left.name}, ${left.likes} liked songs. ${right.name}, ` +
        `${right.likes} liked songs. ${this.comparisonText}. Use arrow keys to explore comparisons.`);
    },
    compareTo(id) {
      const index = groups.findIndex(node => node.id === id);
      if (index < 0) return;
      this.setPair(matrix.row, index, 'center');
    },
    zoom(factor) {
      const span = matrix.zoom(factor);
      this.zoomed = span < groups.length;
      this.canZoomIn = span > Math.min(4, groups.length);
    },
    showAll() { this.zoom(groups.length); },
    key(event) {
      const delta = {ArrowDown: [1, 0], ArrowUp: [-1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1]}[event.key];
      if (!delta) return;
      event.preventDefault();
      this.setPair(clamp(matrix.row + delta[0], 0, groups.length - 1),
        clamp(matrix.col + delta[1], 0, groups.length - 1), 'nearest');
    },
    pointer(event) {
      const hit = matrix.pointer(event);
      if (hit) this.setPair(...hit);
    },
    beginDrag(event) {
      if (event.button !== 0) return;
      event.preventDefault(); this.pointer(event);
      matrix.beginDrag(event);
    },
    endDrag() { matrix.endDrag(); },
    destroy() { matrix?.destroy(); },
  };
}
