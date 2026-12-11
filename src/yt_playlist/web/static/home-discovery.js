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
    postDiscoveryImpressions(state, '/discovery/impressions', {
      kind, ids: recording ? [] : [id], recording_ids: recording ? [recording] : [], view_id: state.viewId,
      offer_id: offer,
      surface: tile.dataset.discoverySurface || null
    })
      .then(() => state.retries.delete(key))
      .catch(() => retryDiscoveryExposure(state, key));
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
    const state = {home, viewId: crypto.randomUUID(), observed: new Set(), subjects: new Map(), seen: new Set(),
      visible: new Set(), timers: new Map(), retries: new Map(), requests: new AbortController(),
      storyImpressions: new Map(), storyFlushPending: false, storyFlushTimer: null};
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
      if (records.some(record => (record.type === 'attributes' &&
          (record.attributeName.startsWith('data-') ||
            [...state.observed].some(tile => record.target.contains(tile)))) ||
          [...record.addedNodes, ...record.removedNodes].some(node =>
            node.nodeType === 1 && (node.matches(subjects) || node.querySelector(subjects)))))
        syncDiscoveryExposure();
    });
    state.mutations.observe(home, {childList: true, subtree: true, attributes: true,
      attributeFilter: ['data-discovery-id', 'data-discovery-recording-id', 'data-discovery-offer', 'class', 'style', 'hidden']});
    for (let ancestor = home.parentElement; ancestor; ancestor = ancestor.parentElement) {
      state.mutations.observe(ancestor, {attributes: true, attributeFilter: ['class', 'style', 'hidden']});
    }
    // A fade can begin at opacity zero without another DOM mutation at its end.
    for (const eventName of ['transitionend', 'animationend']) {
      document.addEventListener(eventName, event => {
        if ([...state.observed].some(tile => event.target.contains(tile))) syncDiscoveryExposure();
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
document.addEventListener('DOMContentLoaded', syncDiscoveryExposure, {signal: homeDiscoveryEvents.signal});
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
  }
  if (!document.hidden) discoveryExposure.observed.forEach(tile => {
    discoveryExposure.observer.unobserve(tile);
    discoveryExposure.observer.observe(tile);
  });
}, {signal: homeDiscoveryEvents.signal});

