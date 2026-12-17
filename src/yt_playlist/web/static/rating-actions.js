// Every copy of a recording shares its saved rating and ordered pending choices.
window.tcRatings = (() => {
  const storageKey = 'tuneconsole-rating-captures';
  let queue = [], running = null, retry = null;
  try {
    const saved = JSON.parse(window.localStorage?.getItem(storageKey) || '[]');
    if (Array.isArray(saved)) queue = saved.filter(action => action && typeof action.id === 'string' &&
      ['LIKE', 'DISLIKE', 'INDIFFERENT'].includes(action.likeStatus) &&
      (Number.isInteger(action.recordingId) || typeof action.videoId === 'string'));
  }
  catch (error) { console.debug('[Rating] pending captures unavailable', error); }
  const waiters = new Map();
  const chosen = new Map();
  const saved = new Map();
  const changed = new Map();
  let revision = 0;
  const key = ({recordingId, videoId}) => recordingId ? `recording:${recordingId}` : videoId;
  for (const action of queue) chosen.set(key(action), action);
  const publish = detail => window.dispatchEvent(new CustomEvent('track-like-changed', {
    detail: {...detail, liked: detail.likeStatus === 'LIKE'},
  }));
  const observe = (subject, status, started = revision) => {
    if (!['LIKE', 'DISLIKE', 'INDIFFERENT'].includes(status)) return;
    const id = key(subject);
    if (chosen.has(id) || (changed.get(id) || 0) > started) return;
    saved.set(id, status);
    publish({...subject, likeStatus: status});
  };
  const save = () => {
    try { window.localStorage?.setItem(storageKey, JSON.stringify(queue)); }
    catch (error) { console.debug('[Rating] pending capture storage unavailable', error); }
  };
  const read = (action, signal = AbortSignal.timeout(5000)) => fetch(action.recordingId
    ? `/track/recording/${action.recordingId}/rating`
    : `/track/rating?video_id=${encodeURIComponent(action.videoId)}`, {
      cache: 'no-store', signal,
    });
  const flush = (reconcileCaptured = false) => {
    if (running) return running;
    running = Promise.resolve().then(async () => {
      for (const action of [...queue]) {
        if (action.captured && !reconcileCaptured) continue;
        let accepted = false;
        let status = action.likeStatus;
        try {
          // A lost reply may already have captured this desired state. Read it
          // before retrying, and never resend an older uncertain choice over a
          // later click on the same recording.
          if (action.uncertain || action.captured) {
            if (queue.some(next => key(next) === key(action) && queue.indexOf(next) > queue.indexOf(action))) {
              accepted = true;
            } else {
              const response = await read(action);
              if (!response.ok) throw new Error('Rating state unavailable');
              status = (await response.json()).status;
              accepted = action.captured || status === action.likeStatus;
            }
          }
          if (!accepted && !action.captured) {
            action.uncertain = true;
            save();
            const response = action.recordingId
              ? await fetch(`/track/recording/${action.recordingId}/rating`, {
                method: 'POST', body: new URLSearchParams({status: action.likeStatus,
                  advance: String(action.advance), listening_choice: action.listeningChoice,
                  ...(action.playerVideo ? {player_video: action.playerVideo, player_brand: action.playerBrand} : {})}),
                signal: AbortSignal.timeout(15000),
              })
              : await fetch('/now-playing/rate', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({videoId: action.videoId, likeStatus: action.likeStatus,
                  playerBrand: action.playerBrand,
                  advance: action.advance, action: action.likeStatus === 'DISLIKE' ? 'dislike' : 'like'}),
                signal: AbortSignal.timeout(15000),
              });
            if (response.ok) {
              const result = await response.json();
              status = result.status;
              accepted = result.ok === true && ['LIKE', 'DISLIKE', 'INDIFFERENT'].includes(status);
            }
          }
        } catch (error) {
          console.debug('[Rating] capture response unavailable', error);
        }
        if (accepted) {
          queue = queue.filter(pending => pending.id !== action.id);
          if (chosen.get(key(action))?.id === action.id) {
            chosen.delete(key(action));
            changed.set(key(action), ++revision);
            observe(action, status);
          }
          save();
        }
        waiters.get(action.id)?.(accepted);
        waiters.delete(action.id);
      }
    }).finally(() => {
      running = null;
      if (queue.some(action => !action.uncertain && !action.captured)) flush();
      else if (queue.some(action => !action.captured) && !retry)
        retry = window.setTimeout?.(() => { retry = null; flush(); }, 3000);
    });
    return running;
  };
  window.addEventListener('online', () => flush());
  window.addEventListener('pageshow', () => flush(true));
  window.addEventListener('app-page-changed', () => flush(true));
  // Restored intent must reach the page's hearts before reconciliation can
  // remove it. pageshow follows component initialization, including Alpine.
  return {
    flush,
    read,
    version() { return revision; },
    observe,
    current(subject) { return chosen.get(key(subject))?.likeStatus || saved.get(key(subject)); },
    pending(subject) {
      const action = chosen.get(key(subject));
      return action && !action.captured ? action.likeStatus : undefined;
    },
    enqueue({recordingId, videoId, likeStatus, playing, advance = true, listeningChoice = ''}) {
      const action = {id: crypto.randomUUID(), recordingId, videoId, likeStatus, advance, listeningChoice};
      // Next can finish before a queued skull reaches the app.
      if (playing?.brand_known && videoId && playing.video_id === videoId) {
        action.playerVideo = playing.video_id;
        action.playerBrand = playing.brand_id || '';
      }
      queue = queue.filter(previous => !previous.captured || key(previous) !== key(action));
      chosen.set(key(action), action);
      changed.set(key(action), ++revision);
      queue.push(action);
      save();
      publish(action);
      const result = new Promise(resolve => waiters.set(action.id, resolve));
      flush();
      return result;
    },
  };
})();
