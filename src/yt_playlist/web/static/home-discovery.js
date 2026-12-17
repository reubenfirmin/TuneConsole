// Exposure belongs to visible recommendations and story headings, never a GET or hidden tab.
// A page's seen set survives fragment polls. A whole article can exceed the viewport.
var discoveryExposure;
var STORY_IMPRESSION_LIMIT = 9; // One prepared edition, matching the endpoint's limit.
var homeDiscoveryEvents;
homeDiscoveryEvents?.abort();
homeDiscoveryEvents = new AbortController();

function exposureSubject(tile) {
  const story = tile.dataset.storySubject;
  const kind = story ? 'story' : tile.dataset.discoveryKind;
  const id = story || tile.dataset.discoveryId;
  const recording = Number(tile.dataset.discoveryRecordingId) || null;
  const offer = tile.closest('[data-discovery-offer]')?.dataset.discoveryOffer;
  return {story, kind, id, recording, offer,
    key: JSON.stringify(story ? [kind, id] : [kind, recording || id, offer])};
}

function exposureVisible(state, tile) {
  return discoveryExposure === state && !document.hidden && state.home.contains(tile) &&
    tile.isConnected && state.visible.has(tile) &&
    tile.checkVisibility({visibilityProperty: true, opacityProperty: true, contentVisibilityAuto: true});
}

function stopDiscoveryExposure(state) {
  if (!state) return;
  state.observer.disconnect();
  state.mutations.disconnect();
  state.timers.forEach(clearTimeout);
  clearTimeout(state.storyFlushTimer);
  state.storyFlushTimer = null;
  state.storyFlushPending = false;
  clearTimeout(state.discoveryFlushTimer);
  state.discoveryFlushTimer = null;
  state.discoveryFlushPending = false;
  state.requests.abort();
}

function retryDiscoveryExposure(state, key) {
  state.seen.delete(key);
  if (discoveryExposure !== state) return;
  const delay = Math.min((state.retries.get(key)?.delay || 500) * 2, 30000);
  state.retries.set(key, {delay, at: Date.now() + delay});
  // A fragment poll may have replaced the original tile during the request.
  for (const tile of state.visible) {
    if (exposureSubject(tile).key === key) scheduleDiscoveryExposure(state, tile);
  }
}

function postDiscoveryImpressions(state, url, payload) {
  return fetch(url, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, keepalive: true,
    signal: AbortSignal.any([state.requests.signal, AbortSignal.timeout(5000)]),
    body: JSON.stringify(payload)
  }).then(response => {
    if (!response.ok) throw new Error('Impression write rejected');
  });
}

function scheduleStoryImpressions(state) {
  if (discoveryExposure !== state || state.storyFlushPending || !state.storyImpressions.size) return;
  state.storyFlushPending = true;
  // Let headings that completed the same dwell arrive together.
  state.storyFlushTimer = setTimeout(() => {
    state.storyFlushTimer = null;
    const queued = Array.from(state.storyImpressions).slice(0, STORY_IMPRESSION_LIMIT);
    for (const [key] of queued) state.storyImpressions.delete(key);
    const batch = queued.filter(([key, {tile}]) => {
      if (exposureVisible(state, tile)) return true;
      state.seen.delete(key);
      for (const current of state.visible) {
        if (exposureSubject(current).key === key) scheduleDiscoveryExposure(state, current);
      }
      return false;
    });
    if (!batch.length) {
      state.storyFlushPending = false;
      scheduleStoryImpressions(state);
      return;
    }
    postDiscoveryImpressions(state, '/home/into-recently/impressions', {
      subjects: batch.map(([, {id}]) => id)
    }).then(() => {
      for (const [key] of batch) state.retries.delete(key);
    }).catch(() => {
      for (const [key] of batch) retryDiscoveryExposure(state, key);
    }).finally(() => {
      state.storyFlushPending = false;
      scheduleStoryImpressions(state);
    });
  }, 16);
}

function scheduleDiscoveryTileImpressions(state) {
  if (discoveryExposure !== state || state.discoveryFlushPending || !state.discoveryImpressions.size) return;
  state.discoveryFlushPending = true;
  state.discoveryFlushTimer = setTimeout(() => {
    state.discoveryFlushTimer = null;
    const entries = Array.from(state.discoveryImpressions.entries());
    state.discoveryImpressions.clear();
    const groups = new Map();
    for (const [key, item] of entries) {
      if (!exposureVisible(state, item.tile)) {
        state.seen.delete(key);
        for (const current of state.visible) {
          if (exposureSubject(current).key === key) scheduleDiscoveryExposure(state, current);
        }
        continue;
      }
      const surface = item.surface || null;
      const groupKey = JSON.stringify([item.kind, item.offer, surface]);
      let group = groups.get(groupKey);
      if (!group) {
        group = {kind: item.kind, offer: item.offer, surface, ids: [], recordingIds: [], keys: []};
        groups.set(groupKey, group);
      }
      if (item.recording) group.recordingIds.push(item.recording);
      else group.ids.push(item.id);
      group.keys.push(key);
    }
    const requests = Array.from(groups.values(), group =>
      postDiscoveryImpressions(state, '/discovery/impressions', {
        kind: group.kind, ids: group.ids, recording_ids: group.recordingIds, view_id: state.viewId,
        offer_id: group.offer, surface: group.surface,
      }).then(() => {
        for (const key of group.keys) state.retries.delete(key);
      }).catch(() => {
        for (const key of group.keys) retryDiscoveryExposure(state, key);
      }));
    Promise.allSettled(requests).finally(() => {
      state.discoveryFlushPending = false;
      scheduleDiscoveryTileImpressions(state);
    });
  }, 50);
}

function scheduleDiscoveryExposure(state, tile) {
  const {story, kind, id, recording, offer, key} = exposureSubject(tile);
  if (!story && ((!id && !recording) || !offer)) return;
  if (!exposureVisible(state, tile) || state.timers.has(tile) || state.seen.has(key)) return;
  // Re-entry still requires the ordinary dwell, and cannot bypass retry backoff.
  const delay = Math.max(750, (state.retries.get(key)?.at || 0) - Date.now());
  state.timers.set(tile, setTimeout(() => {
    state.timers.delete(tile);
    if (!exposureVisible(state, tile) || exposureSubject(tile).key !== key || state.seen.has(key)) return;
    state.seen.add(key);
    if (story) {
      state.storyImpressions.set(key, {id, tile});
      scheduleStoryImpressions(state);
      return;
    }
    state.discoveryImpressions.set(key, {kind, id, recording, offer, surface: tile.dataset.discoverySurface || null, tile});
    scheduleDiscoveryTileImpressions(state);
  }, delay));
}

function syncDiscoveryExposure() {
  const home = document.getElementById('home') || document.getElementById('app-page');
  if (discoveryExposure?.home !== home) {
    stopDiscoveryExposure(discoveryExposure);
    discoveryExposure = null;
  }
  if (!home || !window.IntersectionObserver) return;
  if (!discoveryExposure) {
    const ancestorStyleCache = new WeakMap();
    const state = {home, viewId: crypto.randomUUID(), observed: new Set(), subjects: new Map(), seen: new Set(),
      visible: new Set(), timers: new Map(), retries: new Map(), requests: new AbortController(),
      storyImpressions: new Map(), storyFlushPending: false, storyFlushTimer: null,
      discoveryImpressions: new Map(), discoveryFlushPending: false, discoveryFlushTimer: null,
      pendingSync: false};
    const scheduleSync = () => {
      if (state.pendingSync) return;
      state.pendingSync = true;
      queueMicrotask(() => {
        state.pendingSync = false;
        if (discoveryExposure === state) syncDiscoveryExposure();
      });
    };
    const isAnimationSubtree = target => {
      if (!target || target.nodeType !== 1) return false;
      if (target.namespaceURI === 'http://www.w3.org/2000/svg') return true;
      return Boolean(target.closest?.('.radio-history-art, .radio-space-field, .radio-junction, .gen-stage'));
    };
    const observedContains = target => {
      if (!state.observed.size) return false;
      for (const tile of state.observed) {
        if (target.contains(tile)) return true;
      }
      return false;
    };
    const ancestorStyleVisibility = target => {
      const next = JSON.stringify([target.style?.display || '', target.style?.visibility || '', target.style?.opacity || '']);
      if (ancestorStyleCache.get(target) === next) return false;
      ancestorStyleCache.set(target, next);
      return true;
    };
    state.observer = new IntersectionObserver(entries => {
      entries.forEach(entry => {
        const tile = entry.target;
        if (!entry.isIntersecting || entry.intersectionRatio < .5) {
          state.visible.delete(tile);
          clearTimeout(state.timers.get(tile));
          state.timers.delete(tile);
          return;
        }
        state.visible.add(tile);
        scheduleDiscoveryExposure(state, tile);
      });
    }, {threshold: .5});
    discoveryExposure = state;
    // Alpine inserts/reuses songs and hides the preparing session without a
    // layout change. IntersectionObserver alone cannot see CSS visibility.
    state.mutations = new MutationObserver(records => {
      const subjects = '[data-discovery-id], [data-discovery-recording-id], [data-story-subject]';
      for (const record of records) {
        if (record.type === 'attributes') {
          if (isAnimationSubtree(record.target)) continue;
          if (record.attributeName.startsWith('data-')) {
            scheduleSync();
            return;
          }
          if (state.observed.size === 0) continue;
          if (!home.contains(record.target) && record.attributeName === 'style' && !ancestorStyleVisibility(record.target)) {
            continue;
          }
          if (observedContains(record.target)) {
            scheduleSync();
            return;
          }
          continue;
        }
        for (const list of [record.addedNodes, record.removedNodes]) {
          for (const node of list) {
            if (node.nodeType === 1 && !isAnimationSubtree(node) && (node.matches(subjects) || node.querySelector(subjects))) {
              scheduleSync();
              return;
            }
          }
        }
      }
    });
    state.mutations.observe(home, {childList: true, subtree: true, attributes: true,
      attributeFilter: ['data-discovery-id', 'data-discovery-recording-id', 'data-discovery-offer', 'class', 'style', 'hidden']});
    for (let ancestor = home.parentElement; ancestor; ancestor = ancestor.parentElement) {
      ancestorStyleVisibility(ancestor);
      state.mutations.observe(ancestor, {attributes: true, attributeFilter: ['class', 'style', 'hidden']});
    }
    // A fade can begin at opacity zero without another DOM mutation at its end.
    for (const eventName of ['transitionend', 'animationend']) {
      document.addEventListener(eventName, event => {
        if (!isAnimationSubtree(event.target) && observedContains(event.target)) scheduleSync();
      }, {signal: state.requests.signal});
    }
  }
  const state = discoveryExposure;
  state.observed.forEach(tile => {
    if (home.contains(tile) && state.subjects.get(tile) === exposureSubject(tile).key) return;
    state.observer.unobserve(tile);
    state.observed.delete(tile);
    state.subjects.delete(tile);
    state.visible.delete(tile);
    clearTimeout(state.timers.get(tile));
    state.timers.delete(tile);
  });
  home.querySelectorAll('[data-discovery-id], [data-discovery-recording-id], [data-story-subject]').forEach(tile => {
    if (state.observed.has(tile)) return;
    state.observed.add(tile);
    state.subjects.set(tile, exposureSubject(tile).key);
    state.observer.observe(tile);
  });
  state.observed.forEach(tile => {
    if (exposureVisible(state, tile)) scheduleDiscoveryExposure(state, tile);
    else {
      clearTimeout(state.timers.get(tile));
      state.timers.delete(tile);
    }
  });
}
document.addEventListener('alpine:initialized', syncDiscoveryExposure, {signal: homeDiscoveryEvents.signal});
document.addEventListener('htmx:afterSettle', syncDiscoveryExposure, {signal: homeDiscoveryEvents.signal});
window.addEventListener('app-page-changed', syncDiscoveryExposure, {signal: homeDiscoveryEvents.signal});
document.addEventListener('htmx:beforeCleanupElement', event => {
  if (event.detail.elt !== discoveryExposure?.home) return;
  stopDiscoveryExposure(discoveryExposure);
  discoveryExposure = null;
}, {signal: homeDiscoveryEvents.signal});
document.addEventListener('visibilitychange', () => {
  if (!discoveryExposure) return;
  discoveryExposure.timers.forEach(clearTimeout);
  discoveryExposure.timers.clear();
  if (document.hidden) {
    for (const [key] of discoveryExposure.storyImpressions) discoveryExposure.seen.delete(key);
    discoveryExposure.storyImpressions.clear();
    for (const [key] of discoveryExposure.discoveryImpressions) discoveryExposure.seen.delete(key);
    discoveryExposure.discoveryImpressions.clear();
    if (discoveryExposure.storyFlushTimer !== null) {
      clearTimeout(discoveryExposure.storyFlushTimer);
      discoveryExposure.storyFlushTimer = null;
      discoveryExposure.storyFlushPending = false;
    }
    if (discoveryExposure.discoveryFlushTimer !== null) {
      clearTimeout(discoveryExposure.discoveryFlushTimer);
      discoveryExposure.discoveryFlushTimer = null;
      discoveryExposure.discoveryFlushPending = false;
    }
  }
  if (!document.hidden) discoveryExposure.observed.forEach(tile => {
    discoveryExposure.observer.unobserve(tile);
    discoveryExposure.observer.observe(tile);
  });
}, {signal: homeDiscoveryEvents.signal});

