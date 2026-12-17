// Only browser-visible options are exposure. Hidden Home panels do not contribute.
(() => {
  const observed = new WeakMap();
  const confirmed = new WeakMap();
  const pendingVisible = new Map();
  let flushTimer = null;
  function send(el, kind) {
    const card = el.closest('[data-choice-opportunity]');
    if (!card || !card.dataset.choiceOpportunity || !card.dataset.choiceOption) return Promise.resolve({ok: false});
    return fetch('/home/listening-response', {method: 'POST', keepalive: true,
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
        opportunity_id: card.dataset.choiceOpportunity, option_id: card.dataset.choiceOption, kind
      })});
  }
  function flushVisible() {
    if (flushTimer) { clearTimeout(flushTimer); flushTimer = null; }
    if (!pendingVisible.size) return;
    const batch = Array.from(pendingVisible.values());
    pendingVisible.clear();
    const items = batch.map(({opportunity_id, option_id}) => ({
      opportunity_id, option_id, kind: 'visible'
    }));
    const payload = items.length === 1 ? items[0] : {items};
    fetch('/home/listening-response', {method: 'POST', keepalive: true,
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
    }).then(response => {
      if (!response.ok) return;
      for (const item of batch) {
        if (observed.get(item.card) === item.identity) {
          confirmed.set(item.card, item.identity);
          observer.unobserve(item.card);
        }
      }
    }).catch(() => {});
  }
  function queueVisible(card, identity) {
    const {choiceOpportunity, choiceOption} = card.dataset;
    if (!choiceOpportunity || !choiceOption) return;
    pendingVisible.set(identity, {
      card, identity, opportunity_id: choiceOpportunity, option_id: choiceOption
    });
    if (!flushTimer) flushTimer = setTimeout(flushVisible, 50);
  }
  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      const card = entry.target;
      const identity = observed.get(card);
      if (!card.isConnected || !identity) { observer.unobserve(card); continue; }
      if (confirmed.get(card) === identity) { observer.unobserve(card); continue; }
      const {width, height} = entry.intersectionRect;
      if (entry.isIntersecting && width > 0 && height > 0 && entry.intersectionRatio >= .25 && !document.hidden) {
        queueVisible(card, identity);
      }
    }
  }, {threshold: .25});
  function observe(card) {
    const {choiceOpportunity, choiceOption} = card.dataset;
    const identity = choiceOpportunity && choiceOption && choiceOpportunity + ':' + choiceOption;
    if (identity && confirmed.get(card) === identity) {
      observed.set(card, identity);
      observer.unobserve(card);
      return;
    }
    if (observed.get(card) === identity) return;
    observer.unobserve(card);
    if (identity) {
      observed.set(card, identity);
      observer.observe(card);
    } else {
      observed.delete(card);
    }
  }
  function scan() {
    document.querySelectorAll('[data-choice-opportunity]').forEach(observe);
  }
  document.addEventListener('alpine:initialized', scan);
  document.addEventListener('htmx:afterSwap', scan);
  document.addEventListener('listening-options', scan);
  document.addEventListener('home:mix-settled', event => observe(event.target));
  document.addEventListener('htmx:configRequest', event => {
    // One ID per deliberate request: a transport retry retains it, another click gets another ID.
    if (event.detail.path === '/album/play') event.detail.parameters.action_id = crypto.randomUUID();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (pendingVisible.size) flushVisible();
      return;
    }
    document.querySelectorAll('[data-choice-opportunity]').forEach(card => {
      const {choiceOpportunity, choiceOption} = card.dataset;
      const identity = choiceOpportunity && choiceOption && choiceOpportunity + ':' + choiceOption;
      if (identity && confirmed.get(card) === identity) return;
      observer.unobserve(card);
      if (identity) {
        observed.set(card, identity);
        observer.observe(card);
      }
    });
  });
  document.addEventListener('pagehide', () => { if (pendingVisible.size) flushVisible(); });
  document.addEventListener('click', event => {
    const action = event.target.closest('[data-choice-action]');
    if (action) send(action, action.dataset.choiceAction).catch(() => {});
  });
  document.addEventListener('keydown', event => {
    if (['Enter', ' '].includes(event.key) && event.target.matches('[data-choice-action][role="button"]')) {
      send(event.target, event.target.dataset.choiceAction).catch(() => {});
    }
  });
})();
