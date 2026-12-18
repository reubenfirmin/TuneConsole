// Keep duplicate documents out of the player, WebSockets and Alpine entirely.
(() => {
  const root = document.documentElement;
  const ids = document.currentScript.dataset.extensionIds.split(',').filter(Boolean);
  const parsed = new Promise(resolve => document.addEventListener('DOMContentLoaded', resolve, {once: true}));
  const name = 'tuneconsole-app';
  let lifetime = new AbortController();
  window.addEventListener('pagehide', () => lifetime.abort());
  window.addEventListener('pageshow', event => {
    if (!event.persisted || !lifetime.signal.aborted) return;
    lifetime = new AbortController();
    if (root.dataset.appTab === 'main') open();
    else location.reload();
  });

  async function start() {
    await parsed;
    if (lifetime.signal.aborted) return;
    if (root.dataset.appTab === 'main') return hold();
    root.dataset.appTab = 'main';
    // Alpine mounts teleported dialogs outside the page. Bind their HTMX
    // controls in the same pass as the rest of the document.
    document.addEventListener('alpine:initialized', () => {
      document.body.removeAttribute('hx-disable');
      htmx.process(document.body);
    }, {once: true});
    const scripts = document.getElementById('app-scripts');
    for (const source of scripts.content.querySelectorAll('script')) {
      const script = document.importNode(source, true);
      script.async = source.hasAttribute('async');
      document.head.append(script);
    }
    scripts.remove();
    document.getElementById('other-tab').remove();
    return hold();
  }

  function hold() {
    return new Promise(resolve => lifetime.signal.addEventListener('abort', resolve, {once: true}));
  }

  async function poster() {
    await parsed;
    if (lifetime.signal.aborted) return;
    root.dataset.appTab = 'duplicate';
    document.body.replaceChildren(document.getElementById('other-tab').content);
    document.getElementById('app-scripts').remove();
    const button = document.querySelector('.other-tab');
    for (const id of ids) {
      if (!window.chrome?.runtime?.sendMessage) break;
      try {
        if (!await chrome.runtime.sendMessage(id, {type: 'can-focus-player'})) continue;
        button.disabled = false;
        button.addEventListener('click', async () => {
          try { await chrome.runtime.sendMessage(id, {type: 'focus-player'}); }
          catch (error) { console.debug('Player focus unavailable', error); }
        });
        break;
      } catch { /* Only one of the development and published builds is installed. */ }
    }
  }

  async function claim() {
    const {signal} = lifetime;
    await navigator.locks.request(name, {ifAvailable: true}, async lock => {
      if (lock) return start();
      if (root.dataset.appTab === 'main') return location.reload();
      void poster();
      // Wait for a close without polling. A reload of the original document
      // gets first chance to reclaim its place before a poster takes over.
      while (!signal.aborted) {
        await navigator.locks.request(name, {signal}, () => {});
        await new Promise(resolve => setTimeout(resolve, 350));
        const {held} = await navigator.locks.query();
        if (!held.some(lock => lock.name === name)) {
          if (!signal.aborted) location.reload();
          return;
        }
      }
    });
  }

  function open() {
    if (navigator.locks) claim().catch(error => {
      if (error.name !== 'AbortError') console.error('App tab unavailable', error);
    });
    else void start();
  }
  open();
})();
