/* Six fixed musical axes; inspecting evidence never changes the overall score. */
function tasteEclecticism() {
  return {
    data: null,
    layer: 'combined',
    init() {
      this.data = JSON.parse(this.$el.querySelector('[data-eclecticism]').textContent);
    },
    get current() { return this.data?.layers[this.layer] || {axes: [], recordings: 0}; },
    get axes() { return this.current.axes; },
    get complete() { return this.axes.length === 6 && this.axes.every(axis => axis.value !== null); },
    point(index, value) {
      const angle = -Math.PI / 2 + index * Math.PI / 3;
      const radius = 147 * (value ?? 0) / 100;
      return {x: 320 + Math.cos(angle) * radius, y: 235 + Math.sin(angle) * radius};
    },
    label(index) {
      return [
        {x: 320, y: 39}, {x: 517, y: 132}, {x: 517, y: 330},
        {x: 320, y: 426}, {x: 123, y: 330}, {x: 123, y: 132},
      ][index];
    },
    ringPoints(value) {
      return Array.from({length: 6}, (_, index) => {
        const {x, y} = this.point(index, value);
        return `${x},${y}`;
      }).join(' ');
    },
    path(layer) {
      const axes = this.data?.layers[layer]?.axes || [];
      if (!axes.length) return '';
      if (axes.every(axis => axis.value !== null)) {
        return axes.map((axis, index) => {
          const {x, y} = this.point(index, axis.value);
          return `${index ? 'L' : 'M'}${x},${y}`;
        }).join(' ') + ' Z';
      }
      // Draw only supported adjacent dimensions. Unknown is a gap, never zero.
      return axes.map((axis, index) => {
        const next = (index + 1) % axes.length;
        if (axis.value === null || axes[next].value === null) return '';
        const a = this.point(index, axis.value), b = this.point(next, axes[next].value);
        return `M${a.x},${a.y} L${b.x},${b.y}`;
      }).filter(Boolean).join(' ');
    },
    get description() {
      const title = {combined: 'Combined interests', likes: 'Current likes', listening: 'Listening in the past year'}[this.layer];
      return `${title}. ${this.axes.map(axis => `${axis.label}: ${axis.value === null ? 'unknown' : Math.round(axis.value) + ' out of 100'}`).join('. ')}.`;
    },
    axisDescription(index) {
      const axis = this.axes[index];
      return `${axis.label}: ${axis.value === null ? 'Unknown' : Math.round(axis.value) + ' / 100'}. ${axis.known} / ${this.current.recordings} songs`;
    },
    axisTip(index) {
      const axis = this.axes[index];
      return JSON.stringify({title: axis.label, rows: [
        {l: {combined: 'Combined', likes: 'Likes', listening: 'Listening'}[this.layer],
          v: axis.value === null ? 'Unknown' : Math.round(axis.value) + ' / 100'},
        {l: 'Songs', v: axis.known + ' / ' + this.current.recordings},
      ]});
    },
    get layerNote() {
      if (!this.current.recordings) return this.layer === 'likes' ? 'No liked songs yet.' :
        this.layer === 'listening' ? 'No continued listening recorded in the past year.' : 'Your musical fingerprint will appear here.';
      if (this.layer !== 'combined') return 'The faint outline shows combined interests. The overall score stays combined.';
      return 'Likes and listening together.';
    },
  };
}
