// One observer follows track lists across navigation, swaps and live queue changes.
(() => {
  if (window.tcPlaybackCurves) return;
  window.tcPlaybackCurves = true;
  const selector = 'tr[data-recording-id], .gen-row[data-recording-id], [data-curve-recording], [data-curve-video]';
  const visible = new Set(), pending = new Set();
  const snapshots = new WeakMap();
  let request, current;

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

  // Draw each uninterrupted section separately so seeks leave gaps.
  function curveImage(data, heard) {
    const canvas = document.createElement('canvas');
    canvas.width = 1200;
    canvas.height = 64;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = ctx.strokeStyle = window.themeColor('--accent');
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    for (let start = 0; start < 100;) {
      if (data[2 * start] === 255) { start++; continue; }
      const live = heard?.has(start);
      let end = start + 1;
      while (end < 100 && data[2 * end] !== 255 && heard?.has(end) === live) end++;
      for (const channel of [0, 1]) {
        const y = i => 62 - 58 * (data[2 * i + channel] / 254) ** 2;
        ctx.beginPath();
        ctx.moveTo(start * 12, y(start));
        for (let i = start; i < end; i++) ctx.lineTo(i * 12 + 6, y(i));
        ctx.lineTo(end * 12, y(end - 1));
        if (channel === 0) {
          ctx.lineTo(end * 12, 64);
          ctx.lineTo(start * 12, 64);
          ctx.globalAlpha = live ? .19 : .08;
          ctx.fill();
        } else {
          ctx.globalAlpha = live ? .52 : .19;
          ctx.stroke();
        }
      }
      start = end;
    }
    return 'url("' + canvas.toDataURL() + '")';
  }

  function clear(row) {
    snapshots.delete(row);
    row.classList.remove('has-playback-curve');
    row.style.removeProperty('--playback-curve');
  }

  function paint(recordings) {
    if (document.hidden) return;
    const images = new Map();
    for (const row of visible) {
      const snapshot = snapshots.get(row);
      const id = snapshot?.id ?? identity(row);
      if (!recordings.has(id)) continue;
      const heard = id === current?.id ? current.heard : null;
      let data = snapshot?.data;
      if (heard) {
        data ??= new Uint8Array(200).fill(255);
        // Live samples take precedence even if the initial file read finished later.
        for (const [index, pair] of heard) data.set(pair, 2 * index);
        snapshots.set(row, {id, data});
      }
      if (!data) continue;
      if (!images.has(id)) images.set(id, curveImage(data, heard));
      row.style.setProperty('--playback-curve', images.get(id));
      row.classList.add('has-playback-curve');
    }
  }

  window.addEventListener('playback-levels', event => {
    for (const {recording_id: id, play_id: play, levels} of event.detail) {
      const changed = new Set([id]);
      if (current?.id !== id || current.play !== play) {
        if (current) changed.add(current.id);
        current = {id, play, heard: new Map()};
      }
      for (const [index, rms, peak] of levels) current.heard.set(index, [rms, peak]);
      paint(changed);
    }
  });

  async function refresh() {
    if (request || document.hidden || !pending.size) return;
    const wanted = new Set(Array.from(visible, identity));
    for (const id of pending) if (!wanted.has(id)) pending.delete(id);
    if (!pending.size) return;
    const batch = [...pending].slice(0, 64);
    batch.forEach(id => pending.delete(id));
    request = new AbortController();
    try {
      const response = await fetch('/playback/curves', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(batch),
        signal: AbortSignal.any([request.signal, AbortSignal.timeout(4000)]),
      });
      if (!response.ok) return;
      const {videos, curves} = await response.json();
      request.signal.throwIfAborted();
      const loaded = new Set();
      for (const row of visible) {
        const ref = identity(row);
        if (!batch.includes(ref)) continue;
        const id = typeof ref === 'number' ? ref : videos[rowVideo(row)];
        if (!id) { clear(row); continue; }
        if (!curves[id] && current?.id !== id) clear(row);
        snapshots.set(row, {id, data: curves[id] && Uint8Array.from(curves[id])});
        loaded.add(id);
      }
      paint(loaded);
    } catch (error) {
      if (!request.signal.aborted) console.debug('Playback curves unavailable', error);
    } finally {
      request = null;
      refresh();
    }
  }

  function syncVisible() {
    if (!visible.size || document.hidden) {
      request?.abort();
      pending.clear();
    } else refresh();
  }

  const viewport = new IntersectionObserver(entries => {
    for (const {target: row, isIntersecting} of entries) {
      const id = identity(row);
      if (isIntersecting && row.isConnected && id) {
        visible.add(row);
        pending.add(id);
      } else {
        visible.delete(row);
        clear(row);
      }
    }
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
        if (visible.has(record.target) || record.target.matches(selector)) {
          forget(record.target);
          watch(record.target);
        }
        continue;
      }
      for (const node of record.removedNodes) if (!node.isConnected) visit(node, forget);
      for (const node of record.addedNodes) visit(node, watch);
    }
    if (!visible.size) syncVisible();
  });
  changes.observe(document.body, {childList: true, subtree: true, attributeFilter: [
    'data-curve-recording', 'data-curve-video', 'data-recording-id',
    'data-vid', 'data-video-id',
  ]});
  document.querySelectorAll(selector).forEach(watch);
  function restoreVisible() {
    for (const row of visible) pending.add(identity(row));
    syncVisible();
  }
  document.addEventListener('visibilitychange', restoreVisible);
  window.addEventListener('playback-socket-open', restoreVisible);
})();
