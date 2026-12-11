/* Monthly recap story reel playback, keyboard/touch navigation, and share image export. */
function reel(n) {
  return {
    i: 0, n: n, autoplay: false, _t: null, _x: 0, _y: 0, _gesture: false,
    init() {
      this.$watch('i', () => this.enter());
      this.$nextTick(() => this.enter());
      this._key = (e) => {
        if (e.key === 'ArrowRight' || e.key === ' ') { e.preventDefault(); this.next(); }
        else if (e.key === 'ArrowLeft') this.prev();
        else if (e.key === 'Escape') window.location.href = '/';
      };
      window.addEventListener('keydown', this._key);
    },
    destroy() { clearTimeout(this._t); window.removeEventListener('keydown', this._key); },
    go(k) { this.i = Math.max(0, Math.min(this.n - 1, k)); },
    next() { if (this.i < this.n - 1) this.i++; else window.location.href = '/'; },
    prev() { this.go(this.i - 1); },
    tap(e) {
      if (e.defaultPrevented || e.target.closest('a, button') || this._gesture) return;
      // The right 65% advances; the left 35% goes back, including inside detail panels.
      if (e.clientX < window.innerWidth * .35) this.prev(); else this.next();
    },
    toggleAuto() { this.autoplay = !this.autoplay; this._tick(); },
    _tick() { clearTimeout(this._t); if (this.autoplay && this.i < this.n - 1) this._t = setTimeout(() => this.next(), 5200); },
    ts(e) {
      this._x = e.changedTouches[0].clientX; this._y = e.changedTouches[0].clientY;
      this._gesture = false;
    },
    te(e) {
      const dx = e.changedTouches[0].clientX - this._x, dy = e.changedTouches[0].clientY - this._y;
      this._gesture = Math.abs(dx) > 10 || Math.abs(dy) > 10;
      if (Math.abs(dx) <= Math.abs(dy) || e.target.closest('a, button')) return;
      if (dx < -40) this.next(); else if (dx > 40) this.prev();
    },
    enter() {
      this._tick();
      const slide = this.$refs['slide' + this.i];
      if (!slide) return;
      // Always animate: prefers-reduced-motion is deliberately NOT honored here.
      slide.querySelectorAll('[data-count]').forEach(el => {
        const target = +el.dataset.count, dur = 850, t0 = performance.now();
        el.textContent = '0';
        const step = t => { const p = Math.min(1, (t - t0) / dur);
          el.textContent = Math.round(target * (1 - Math.pow(1 - p, 3))).toLocaleString();
          if (p < 1) requestAnimationFrame(step); };
        requestAnimationFrame(step);
      });
    },
    async share(card) {
      // Draw the share card DIRECTLY on a canvas (not via SVG foreignObject, which rasterises the HTML
      // with no stylesheet -> unstyled + fallback fonts). Full control, real Hanken Grotesk.
      if (!card) return;
      const d = card.dataset, W = 1080, H = 1350, cx = W / 2;
      try { if (document.fonts) await document.fonts.load('800 100px "Hanken Grotesk"'); } catch (e) {}
      const cv = document.createElement('canvas'); cv.width = W; cv.height = H;
      const ctx = cv.getContext('2d'); ctx.textAlign = 'center';
      const F = (w, s) => `${w} ${s}px "Hanken Grotesk", system-ui, sans-serif`;
      // Colours resolve from the stylesheet's tokens via theme.js; the canvas holds no palette.
      const T = window.themeColor, alpha = window.themeAlpha;
      let bg = ctx.createLinearGradient(0, 0, 0, H);
      bg.addColorStop(0, T('--card-top')); bg.addColorStop(1, T('--card-bottom'));
      ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
      // d.hue arrives as a token reference (e.g. `var(--fam-house)`) from web/theme.py.
      const hue = T(d.hue ? d.hue.replace(/^var\(|\)$/g, '') : '--fam-house');
      const ay = H * 0.31, ar = W * 0.42;
      let ag = ctx.createRadialGradient(cx, ay, 8, cx, ay, ar);
      ag.addColorStop(0, T('--card-halo')); ag.addColorStop(0.30, hue);
      ag.addColorStop(0.62, alpha(hue, 0.667)); ag.addColorStop(0.82, T('--card-glow'));
      ag.addColorStop(1, alpha(hue, 0));
      ctx.fillStyle = ag; ctx.beginPath(); ctx.arc(cx, ay, ar, 0, 6.29); ctx.fill();
      ctx.fillStyle = T('--card-ink'); ctx.letterSpacing = '7px'; ctx.font = F(700, 30);
      ctx.fillText(('Your ' + (d.month || '')).toUpperCase(), cx, H * 0.585);
      ctx.letterSpacing = '0px';
      const ng = ctx.createLinearGradient(W * 0.12, 0, W * 0.88, 0);
      ng.addColorStop(0, T('--reel-ink')); ng.addColorStop(0.5, T('--p-purple-300')); ng.addColorStop(1, T('--teal'));
      ctx.fillStyle = ng;
      const size = 118; ctx.font = F(800, size);
      const words = (d.personality || '').split(' '), lines = []; let line = '';
      for (const w of words) { const t = line ? line + ' ' + w : w;
        if (ctx.measureText(t).width > W * 0.84 && line) { lines.push(line); line = w; } else line = t; }
      if (line) lines.push(line);
      let y = H * 0.665; for (const l of lines) { ctx.fillText(l, cx, y); y += size * 0.97; }
      const stats = [[d.plays, 'PLAYS'], [d.days, 'DAYS']];
      if (d.artist) stats.push([d.artist, 'MOST PLAYED']);
      const gap = W * 0.72 / stats.length, x0 = cx - gap * (stats.length - 1) / 2, sy = H * 0.865;
      stats.forEach(([v, lab], i) => { const x = x0 + gap * i, s = String(v);
        ctx.fillStyle = T('--reel-ink'); ctx.font = F(800, s.length > 9 ? Math.max(28, 460 / s.length) : 48);
        ctx.fillText(s, x, sy);
        ctx.fillStyle = T('--card-ink-2'); ctx.letterSpacing = '2px'; ctx.font = F(600, 21);
        ctx.fillText(lab, x, sy + 40); ctx.letterSpacing = '0px';
      });
      ctx.fillStyle = T('--card-ink-3'); ctx.letterSpacing = '6px'; ctx.font = F(600, 24);
      ctx.fillText('TUNECONSOLE', cx, H * 0.955); ctx.letterSpacing = '0px';
      const a = document.createElement('a');
      a.download = 'your-' + (d.month || 'recap').toLowerCase() + '.png';
      a.href = cv.toDataURL('image/png'); a.click();
    }
  };
}
