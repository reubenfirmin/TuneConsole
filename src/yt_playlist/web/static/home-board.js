// Mix Tape offers reveal a preview. Their saved songs use the ordinary playlist page.
// HTMX refreshes offers; this layer animates the artwork during replacement.
var homeBoardEvents;
homeBoardEvents?.abort();
homeBoardEvents = new AbortController();
function genPayload(id) { return document.querySelector('#' + CSS.escape(id) + ' > .gen-card-body'); }
function genName(id) { const el = genPayload(id); return el ? el.dataset.name : ''; }
function genRecipe(id) { const el = genPayload(id); return el ? (el.dataset.recipe || '') : ''; }

function genHomeBusy(root) {
  return !!root.querySelector('.gen-card.is-focused, [data-generation-pending], [data-generation-error]');
}

function automaticMixRefresh(detail) {
  const path = new URL(detail.requestConfig?.path || '/', location.origin);
  return detail.requestConfig?.verb === 'get' && path.origin === location.origin
    && path.pathname === '/home/cards' && path.searchParams.has('prepare_attempt');
}

var homeBoardUpdates = homeBoardUpdates || new Set();
var homeRefreshRevisions = homeRefreshRevisions || new WeakMap();
var homeBoardRevision = homeBoardRevision || 0;

function homeBoardRefreshGuard(root) {
  const revision = homeBoardRevision;
  return () => revision === homeBoardRevision && !homeBoardUpdates.size && !genHomeBusy(root);
}

document.addEventListener('htmx:beforeRequest', event => {
  const detail = event.detail;
  if (detail.elt?.id === 'home-vibe-form' && detail.target?.id === 'home-mode-cards') {
    // The new selection delivers its own board. Release any read or retry for
    // the previous board before HTMX registers the new request's generation.
    window.cancelReadFragment(detail.target);
  }
  if (automaticMixRefresh(detail)) {
    if (homeBoardUpdates.size || genHomeBusy(detail.target)) event.preventDefault();
  }
}, {signal: homeBoardEvents.signal});

document.addEventListener('htmx:beforeSend', event => {
  const detail = event.detail;
  if (automaticMixRefresh(detail)) {
    homeRefreshRevisions.set(detail.xhr, homeBoardRevision);
  } else if (detail.requestConfig?.verb === 'post'
      && ['home-mode-cards', 'fingerprint'].includes(detail.target?.id)) {
    homeBoardRevision++;
    homeBoardUpdates.add(detail.xhr);
  }
}, {signal: homeBoardEvents.signal});

document.addEventListener('htmx:afterRequest', event => {
  homeBoardUpdates.delete(event.detail.xhr);
}, {signal: homeBoardEvents.signal});

document.addEventListener('htmx:beforeSwap', event => {
  const target = event.detail.target;
  if (target?.id === 'home-mode-cards' && automaticMixRefresh(event.detail)
      && (homeBoardUpdates.size || homeRefreshRevisions.get(event.detail.xhr) !== homeBoardRevision
          || genHomeBusy(target))) {
    // A request may already be in flight when a mix opens. Keep its shell and
    // save target mounted. An older refresh must also yield to a new tuning
    // request, even if its response arrives after that request has finished.
    event.detail.shouldSwap = false;
  }
}, {signal: homeBoardEvents.signal});

function genReveal(id) {
  const card = document.getElementById(id);
  if (!card) return;
  // Preview the same retained selection that Play will save, including after
  // an interrupted save restores its chosen tracks on return to Home.
  const tracks = JSON.parse(genTracks(id));
  const list = card.querySelector('.gen-list');
  list.replaceChildren(...tracks.map((track, index) => {
    const row = document.createElement('li'); row.className = 'gen-row';
    row.dataset.curveRecording = track.recording_id || '';
    row.dataset.curveVideo = track.video_id || '';
    const number = document.createElement('span'); number.className = 'gen-index';
    number.setAttribute('aria-hidden', 'true'); number.textContent = index + 1;
    const source = track.thumbnail || (track.video_id &&
      'https://i.ytimg.com/vi/' + encodeURIComponent(track.video_id) + '/hqdefault.jpg');
    const art = window.trackThumbnail({...track, thumbnail: source}, 'gen-th');
    const image = art.querySelector('img');
    if (image && track.video_id) {
      image.onerror = () => {
        if (!image.dataset.fallback) {
          image.dataset.fallback = '1';
          image.src = 'https://i.ytimg.com/vi/' + encodeURIComponent(track.video_id) + '/mqdefault.jpg';
        } else image.remove();
      };
    }
    const title = document.createElement('a'); title.className = 'gen-title';
    title.href = trackUrl(track); title.title = 'Track details'; title.textContent = track.title;
    const artist = document.createElement('span'); artist.className = 'gen-artist'; artist.textContent = track.artist;
    const meta = document.createElement('span'); meta.className = 'gen-meta'; meta.append(title, artist);
    row.append(number, art, meta);
    return row;
  }));
  card.querySelector('.gen-sheet-head strong').textContent = tracks.length;
  requestAnimationFrame(() => {
    requestAnimationFrame(() => {
      const back = card.querySelector('.gen-back')?.getBoundingClientRect();
      if (back?.width) {
        const navigation = document.querySelector('.topbar')?.getBoundingClientRect();
        const top = navigation && navigation.left < back.right && navigation.right > back.left
          ? Math.max(0, navigation.bottom) : 0;
        window.scrollTo({top: Math.max(0, scrollY + back.top - top - 12), behavior: 'smooth'});
      }
      card.querySelector('.gen-play')?.focus({preventScroll: true});
    });
  });
}

function genTracks(id) {
  return genPayload(id)?.dataset.tracks || '[]';
}

var mixRegenerations = mixRegenerations || new WeakMap();

function finishMixRegeneration(card, failed = false) {
  const state = mixRegenerations.get(card);
  if (!state) return;
  clearTimeout(state.timer);
  state.animations.forEach(animation => animation.cancel());
  delete state.button.dataset.regenerating;
  state.button.removeAttribute('aria-busy');
  card.classList.remove('is-regenerating');
  mixRegenerations.delete(card);
  if (failed) {
    const error = document.createElement('p');
    error.className = 'section-note gen-refresh-error';
    error.setAttribute('role', 'alert');
    error.textContent = 'Couldn’t regenerate this mix. Your mix is still here. Try again.';
    card.querySelector('.gen-card-body').prepend(error);
  }
}

function regenerateMix(button) {
  if (!button || button.dataset.regenerating === '1') return;
  const card = button.closest('.gen-card');
  if (!card || mixRegenerations.has(card)) return;
  card.querySelector('.gen-refresh-error')?.remove();
  const state = {button, animations: [], transitioning: false, timer: null};
  mixRegenerations.set(card, state);
  button.dataset.regenerating = '1';
  button.setAttribute('aria-busy', 'true');
  card.classList.add('is-regenerating');
  Array.from(card.querySelectorAll('.gen-poster-cell')).forEach((row, index) => {
    state.animations.push(row.animate([
      { opacity: 1, filter: 'saturate(1)', transform: 'translateX(0)' },
      { opacity: .58, filter: 'saturate(.35)', transform: 'translateX(.22rem)' },
      { opacity: 1, filter: 'saturate(1)', transform: 'translateX(0)' }
    ], { duration: 1250, delay: index * 55, iterations: Infinity, easing: 'ease-in-out' }));
  });
  try { htmx.trigger(button, 'mix-regenerate'); }
  catch (_) { finishMixRegeneration(card, true); }
}

document.addEventListener('htmx:afterRequest', event => {
  const card = event.detail.elt?.closest('.gen-card');
  const state = card && mixRegenerations.get(card);
  if (!state || state.button !== event.detail.elt) return;
  // A successful response finishes after the custom transition. Every other completion,
  // including a network error or a response that never reached beforeSwap, releases the guard.
  if (!event.detail.successful || !state.transitioning) finishMixRegeneration(card, true);
}, {signal: homeBoardEvents.signal});

document.addEventListener('htmx:beforeSwap', (event) => {
  const target = event.detail.target;
  if (!target || !target.matches('.gen-card-body')) return;
  const card = target.closest('.gen-card.is-regenerating');
  const state = card && mixRegenerations.get(card);
  if (!state) return;
  event.detail.shouldSwap = false;
  const response = new DOMParser().parseFromString(event.detail.serverResponse, 'text/html');
  const replacement = response.getElementById(target.id);
  const replacementCard = replacement?.closest('.gen-card');
  if (event.detail.xhr.status < 200 || event.detail.xhr.status >= 300
      || !replacement?.matches('.gen-card-body') || !replacement.querySelector('.gen-head')) {
    finishMixRegeneration(card, true);
    return;
  }

  state.transitioning = true;
  state.animations.forEach(animation => animation.cancel());
  state.animations = [];
  const rows = Array.from(target.querySelectorAll('.gen-poster-cell'));
  const step = 38;
  const duration = 280;
  rows.forEach((row, index) => {
    state.animations.push(row.animate([
      { opacity: 1, transform: 'translateX(0) scale(1)', filter: 'blur(0)' },
      { opacity: 0, transform: 'translateX(1.25rem) scale(.97)', filter: 'blur(5px)' }
    ], { duration, delay: index * step, easing: 'cubic-bezier(.55,0,.8,.35)', fill: 'both' }));
  });

  const sequenceLength = duration + Math.max(0, rows.length - 1) * step;
  state.timer = window.setTimeout(() => {
    const incoming = Array.from(replacement.querySelectorAll('.gen-poster-cell'));
    incoming.forEach((row) => { row.style.opacity = '0'; });
    target.replaceChildren(...replacement.childNodes);
    target.dataset.name = replacement.dataset.name || '';
    target.dataset.genres = replacement.dataset.genres || '[]';
    target.dataset.tracks = replacement.dataset.tracks || '[]';
    if (replacement.dataset.recipe) target.dataset.recipe = replacement.dataset.recipe;
    else delete target.dataset.recipe;
    for (const attribute of ['data-choice-opportunity', 'data-choice-option']) {
      const value = replacementCard?.getAttribute(attribute);
      if (value) card.setAttribute(attribute, value);
      else card.removeAttribute(attribute);
    }
    htmx.process(target);
    const enterStep = 44;
    incoming.forEach((row, index) => {
      const animation = row.animate([
        { opacity: 0, transform: 'translateX(-1rem) scale(.98)', filter: 'blur(5px)' },
        { opacity: 1, transform: 'translateX(0) scale(1)', filter: 'blur(0)' }
      ], { duration: 400, delay: index * enterStep,
           easing: 'cubic-bezier(.18,.78,.2,1)', fill: 'both' });
      animation.finished.then(() => row.style.removeProperty('opacity')).catch(() => {});
    });
    finishMixRegeneration(card);
    if (card.classList.contains('is-focused')) genReveal(card.id);
    // This animated replacement bypasses HTMX's swap/settle events.
    card.dispatchEvent(new CustomEvent('home:mix-settled', {bubbles: true}));
  }, sequenceLength + 20);
}, {signal: homeBoardEvents.signal});

document.addEventListener('htmx:beforeCleanupElement', event => {
  const element = event.detail.elt;
  if (element.matches?.('.gen-card')) finishMixRegeneration(element);
}, {signal: homeBoardEvents.signal});

