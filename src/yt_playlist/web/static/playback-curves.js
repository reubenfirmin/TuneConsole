// One observer follows track lists across navigation, swaps and live queue changes.
(() => {
  if (window.tcPlaybackCurves) return;
  window.tcPlaybackCurves = true;
  const selector = 'tr[data-recording-id], .gen-row[data-recording-id], [data-curve-recording], [data-curve-video]';
  const visible = new Set(), pending = new Set();
  const snapshots = new WeakMap();
  const retryDelays = [300, 1000, 2500];
  const retries = new Map();
  let request, current, sparkTimer;

  function rowVideo(row) {
    return row.dataset.curveVideo || row.dataset.vid || row.dataset.videoId;
  }

  function identity(row) {
    const d = row.dataset;
    const id = Number(d.recordingId || d.curveRecording);
    if (Number.isSafeInteger(id) && id > 0) return id;
    const video = rowVideo(row);
    return video && /^[a-zA-Z0-9_-]{1,128}$/.test(video) ? 'video:' + video : null;
  }

  function liveIdentity(row) {
    const id = Number(row.dataset.liveRecordingId);
    return Number.isSafeInteger(id) && id > 0 ? id : null;
  }

  function curveHeight(rms) {
    // Undo the stored -60..0 dB scale. Mean-square power of 0.1 fills
    // half the plot. Ease off above 75% so loud passages still have room.
    const power = 10 ** (6 * (rms / 254 - 1));
    const height = 5 * power;
    const level = height <= .75 ? height : 1 - .25 / (1 + 4 * (height - .75));
    return 59 - Math.round(54 * level);
  }

  function curveSpark(size, tip, from) {
    // Echo the Now Playing progress light with a blue core and softer glow.
    const step = 1200 / size;
    const position = point => (point.index + 1) * step + ' ' + point.y;
    return '<radialGradient id="halo">' +
      '<stop stop-color="currentColor" stop-opacity=".65"/>' +
      '<stop offset=".42" stop-color="currentColor" stop-opacity=".3"/>' +
      '<stop offset="1" stop-color="currentColor" stop-opacity="0"/></radialGradient>' +
      '<g transform="scale(' + 1 / step + ' 1)">' +
      '<g id="spark" transform="translate(' + position(tip) + ')">' +
      (from ? '<animateTransform attributeName="transform" type="translate" from="' +
        position(from) + '" to="' + position(tip) + '" dur=".5s" fill="freeze"/>' : '') +
      '<circle r="12" fill="url(#halo)"/>' +
      '<path d="M0 0h0" stroke="' + window.themeColor('--accent-2') +
      '" stroke-linecap="round" stroke-width="4" vector-effect="non-scaling-stroke"/></g></g>';
  }

  function curveImage(data, heard, tip, from) {
    const size = data.length / 2;
    const accent = window.themeColor('--accent');
    let svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="64" viewBox="0 0 ' +
      size + ' 64" preserveAspectRatio="none" color="' + accent + '">' +
      (heard?.size ? '<linearGradient id="curveFill" x2="0" y2="1"><stop stop-color="currentColor"/>' +
        '<stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient>' : '');
    for (let start = 0; start < size;) {
      if (data[2 * start] === 255) { start++; continue; }
      const live = heard?.has(start);
      // Trace the tops of the measured intervals. Join live and saved
      // sections at their shared edge, leaving actual seeks empty.
      let end = start;
      let height = curveHeight(data[2 * start]);
      let line = 'M' + start + ' ' + height;
      while (end < size && data[2 * end] !== 255 && heard?.has(end) === live) {
        const next = curveHeight(data[2 * end]);
        if (next !== height) line += 'H' + end + 'V' + next;
        height = next;
        end++;
      }
      line += 'H' + end;
      if (end < size && data[2 * end] !== 255) line += 'V' + curveHeight(data[2 * end]);
      svg += '<g opacity="' + (live ? .62 : .3) + '">' +
        (live ? '<path fill="url(#curveFill)" opacity=".36" d="' + line + 'V64H' + start + 'Z"/>' : '') +
        '<path fill="none" stroke="currentColor" stroke-width="1.7" vector-effect="non-scaling-stroke" d="' +
        line + '"/></g>';
      start = end;
    }
    if (tip) svg += curveSpark(size, tip, from);
    return 'url("data:image/svg+xml,' + encodeURIComponent(svg + '</svg>') + '")';
  }

  // The cover (including fallback art) hides the beginning of a full-width
  // trace. Fit the entire song after it without moving any cells or controls.
  const layout = new ResizeObserver(entries => {
    for (const {target: row} of entries) {
      const cover = row.querySelector('.art-track');
      const box = row.getBoundingClientRect();
      const start = cover ? Math.ceil(cover.getBoundingClientRect().right - box.left) : 0;
      if (start > 0 && start < box.width) row.style.setProperty('--curve-start', start + 'px');
      else row.style.removeProperty('--curve-start');
    }
  });

  function clear(row) {
    snapshots.delete(row);
    layout.unobserve(row);
    row.style.removeProperty('--curve-start');
    row.classList.remove('has-playback-curve');
    row.style.removeProperty('--playback-curve');
  }

  function replayCurve(previous, size, base) {
    const data = base ? Uint8Array.from(base) : new Uint8Array(size * 2).fill(255);
    if (!previous) return data;
    // The live base covers the current file only. The displayed curve may
    // also contain earlier recording IDs. Map those measurements to the new
    // duration just like the file reader, filling only gaps in the base.
    const oldSize = previous.length / 2;
    const steps = Math.max(oldSize, size);
    for (let i = 0; i < steps; i++) {
      const src = 2 * Math.floor(i * oldSize / steps);
      const dst = 2 * Math.floor(i * size / steps);
      if (previous[src] === 255 || (base && base[dst] !== 255)) continue;
      if (data[dst] === 255 || previous[src] > data[dst]) {
        data[dst] = previous[src];
        data[dst + 1] = previous[src + 1];
      }
    }
    return data;
  }

  function paint(recordings, from) {
    if (document.hidden) return;
    const images = new Map();
    for (const row of visible) {
      const snapshot = snapshots.get(row);
      const id = snapshot?.id ?? identity(row);
      const liveId = liveIdentity(row);
      if (!recordings.has(id) && !(liveId && recordings.has(liveId))) continue;
      const live = (id === current?.id) || (liveId && liveId === current?.id);
      const heard = live ? current.heard : null;
      let data = snapshot?.data;
      if (heard) {
        if (data?.length !== current.size * 2) {
          data = replayCurve(data, current.size, current.base);
        }
        // Live samples take precedence even if the initial file read finished later.
        for (const [index, pair] of heard) data.set(pair, 2 * index);
        snapshots.set(row, {id, data});
      }
      if (!data) continue;
      const key = `${id}:${live ? current.id : ''}`;
      if (!images.has(key)) images.set(key, curveImage(data, heard, heard && current.tip, from));
      layout.observe(row);
      row.style.setProperty('--playback-curve', images.get(key));
      row.classList.add('has-playback-curve');
    }
  }

  window.addEventListener('playback-levels', event => {
    for (const {recording_id: id, play_id: play, bucket_count: size, levels, base} of event.detail) {
      const changed = new Set([id]);
      const newPlay = current?.id !== id || current.play !== play;
      if (newPlay || current.size !== size) {
        if (current) changed.add(current.id);
        current = {id, play, size, base, heard: new Map()};
      }
      if (newPlay) {
        // Play can register a search result after its first lookup. Resolve
        // visible video-only rows once, then paint the samples heard meanwhile.
        for (const row of visible) {
          if (snapshots.has(row)) continue;
          const ref = identity(row);
          if (typeof ref === 'string') pending.add(ref);
        }
        syncVisible();
      }
      const from = current.tip;
      for (const [index, rms, peak] of levels) {
        current.heard.set(index, [rms, peak]);
        // Only the light averages its height. Reset on seeks and after a pause.
        const y = curveHeight(rms);
        const last = current.tip;
        current.tip = {index, y: last && index === last.index + 1 ? (3 * last.y + y) / 4 : y};
      }
      paint(changed, from && current.tip.index === from.index + 1 ? from : null);
      // A stopped or paused player sends no new samples. Clear only its spark.
      clearTimeout(sparkTimer);
      sparkTimer = setTimeout(() => {
        current.tip = null;
        paint(new Set([id]));
      }, 1250);
    }
  });

  // A transient failure must not leave stationary rows blank. Retry only
  // failed references still on screen, without delaying newly visible rows.
  function retryVisible(batch) {
    const groups = new Map();
    for (const ref of batch) {
      const attempt = retries.get(ref) || 0;
      if (attempt >= retryDelays.length || pending.has(ref)) continue;
      retries.set(ref, attempt + 1);
      if (!groups.has(attempt)) groups.set(attempt, []);
      groups.get(attempt).push(ref);
    }
    for (const [attempt, refs] of groups) {
      setTimeout(() => {
        for (const ref of refs) if (retries.get(ref) === attempt + 1) pending.add(ref);
        syncVisible();
      }, retryDelays[attempt]);
    }
  }

  async function refresh() {
    if (request || document.hidden || !pending.size) return;
    const wanted = new Set(Array.from(visible, identity));
    for (const id of pending) if (!wanted.has(id)) pending.delete(id);
    if (!pending.size) return;
    const batch = [...pending].slice(0, 64);
    batch.forEach(id => pending.delete(id));
    const before = new Map();
    for (const row of visible) {
      if (batch.includes(identity(row))) before.set(row, snapshots.get(row));
    }
    request = new AbortController();
    try {
      const response = await fetch('/playback/curves', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(batch),
        signal: AbortSignal.any([request.signal, AbortSignal.timeout(4000)]),
      });
      if (!response.ok) {
        if (response.status >= 500 || response.status === 408 || response.status === 429) retryVisible(batch);
        return;
      }
      const {videos, curves} = await response.json();
      request.signal.throwIfAborted();
      for (const ref of batch) retries.delete(ref);
      const loaded = new Set();
      for (const row of visible) {
        const ref = identity(row);
        if (!batch.includes(ref)) continue;
        const id = typeof ref === 'number' ? ref : videos[rowVideo(row)];
        if (!id) { clear(row); continue; }
        // Playback may have started and advanced again during this read.
        // A newer drawing owns the intervals it measured, even after Next.
        const latest = snapshots.get(row);
        const data = latest?.id === id && latest.data && latest !== before.get(row)
          ? replayCurve(curves[id], latest.data.length / 2, latest.data)
          : curves[id] && Uint8Array.from(curves[id]);
        if (!data && current?.id !== id) clear(row);
        snapshots.set(row, {id, data});
        loaded.add(id);
      }
      paint(loaded);
    } catch (error) {
      if (!request.signal.aborted) {
        console.debug('Playback curves unavailable', error);
        retryVisible(batch);
      }
    } finally {
      request = null;
      refresh();
    }
  }

  function syncVisible() {
    if (retries.size) {
      const wanted = new Set(Array.from(visible, identity));
      for (const ref of retries.keys()) if (document.hidden || !wanted.has(ref)) retries.delete(ref);
    }
    if (!visible.size || document.hidden) {
      request?.abort();
      pending.clear();
    } else refresh();
  }

  const viewport = new IntersectionObserver(entries => {
    let showLive = false;
    for (const {target: row, isIntersecting} of entries) {
      const id = identity(row);
      const liveId = liveIdentity(row);
      if (isIntersecting && row.isConnected && id) {
        visible.add(row);
        pending.add(id);
        if (id === current?.id || (liveId && liveId === current?.id)) showLive = true;
      } else {
        visible.delete(row);
        clear(row);
      }
    }
    // On Air can replace the row after the first levels arrive. Draw what
    // we already heard while the saved curve loads in the background.
    if (showLive) paint(new Set([current.id]));
    syncVisible();
  }, {rootMargin: '200px'});

  function watch(row) {
    if (row.isConnected && row.matches(selector) && identity(row)) viewport.observe(row);
  }
  function forget(row) {
    viewport.unobserve(row);
    visible.delete(row);
    clear(row);
  }
  function visit(node, handle) {
    if (node.nodeType !== 1) return;
    if (node.matches(selector)) handle(node);
    node.querySelectorAll(selector).forEach(handle);
  }
  const changes = new MutationObserver(records => {
    for (const record of records) {
      if (record.type === 'attributes') {
        if (record.attributeName === 'data-live-recording-id') {
          if (visible.has(record.target)) {
            const repaint = new Set([identity(record.target)]);
            if (current) repaint.add(current.id);
            paint(repaint);
          }
          continue;
        }
        if (visible.has(record.target) || record.target.matches(selector)) {
          forget(record.target);
          watch(record.target);
        }
        continue;
      }
      for (const node of record.removedNodes) if (!node.isConnected) visit(node, forget);
      for (const node of record.addedNodes) visit(node, watch);
    }
    if (!visible.size || retries.size) syncVisible();
  });
  changes.observe(document.body, {childList: true, subtree: true, attributeFilter: [
    'data-curve-recording', 'data-curve-video', 'data-recording-id', 'data-live-recording-id',
    'data-vid', 'data-video-id',
  ]});
  document.querySelectorAll(selector).forEach(watch);
  function restoreVisible() {
    if (current) paint(new Set([current.id]));
    for (const row of visible) pending.add(identity(row));
    syncVisible();
  }
  document.addEventListener('visibilitychange', restoreVisible);
  window.addEventListener('playback-socket-open', restoreVisible);
})();
