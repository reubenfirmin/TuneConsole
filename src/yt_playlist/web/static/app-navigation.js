/* Keep a recoverable document while server-rendered pages change around it,
 * including TV's connected iframe.
 * The Navigation API covers links, forms, scripted redirects, and Back/Forward:
 * https://developer.chrome.com/docs/web-platform/navigation-api
 */
(() => {
  let scripts = null, renderedUrl = location.href, pageBodyClasses = null;
  let activePage = null, recovery = null;
  const writes = new Set();
  document.addEventListener('htmx:beforeSend', event => {
    if (!['get', 'head'].includes(event.detail.requestConfig?.verb?.toLowerCase())) writes.add(event.detail.xhr);
  });
  document.addEventListener('htmx:afterRequest', event => writes.delete(event.detail.xhr));
  const assetKey = url => new URL(url, location.href).pathname;
  const bundledScripts = script => (script.dataset.includes || '').split(' ').filter(Boolean)
    .map(name => '/static/' + name + '.js');

  function cancelRecovery() {
    if (!recovery) return;
    clearTimeout(recovery.timer);
    recovery.controller.abort();
    recovery = null;
  }

  function recoverPage(url) {
    // One owner survives repeated failures. A later navigation cancels both
    // its backoff and its active read, so old destinations cannot reappear.
    if (recovery && recovery.url !== url) cancelRecovery();
    const state = recovery ||= {url, attempt: 0, controller: new AbortController()};
    clearTimeout(state.timer);
    state.timer = setTimeout(() => showPage({destination: {url},
      info: {refresh: true, recovery: state}, signal: state.controller.signal}),
    Math.min(30000, 2000 * 2 ** Math.min(state.attempt++, 4)));
  }
  window.addEventListener('pagehide', cancelRecovery);

  function assetMaps() {
    if (scripts) return;
    scripts = new Map();
    for (const script of [...document.scripts].filter(script => script.src)) {
      const version = new URL(script.src).search;
      for (const source of [script.src, ...bundledScripts(script).map(path => path + version)]) {
        scripts.set(assetKey(source), {src: new URL(source, location.href).href, loaded: Promise.resolve()});
      }
    }
  }

  async function loadAssets(page, signal) {
    assetMaps();
    await loadStyles(page, signal);
    await loadScripts(page, signal, false);
    signal.throwIfAborted();
  }

  function loadScript(source) {
    const url = new URL(source.getAttribute('src'), location.href).href;
    const key = assetKey(url);
    const current = scripts.get(key);
    // The document owns the player and framework for its lifetime. Home's
    // page scripts can change with the incoming HTML without replacing either.
    if (current && (!source.hasAttribute('data-page-script') || current.src === url)) return current.loaded;
    const loaded = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      for (const attribute of source.attributes) script.setAttribute(attribute.name, attribute.value);
      script.async = false;
      const fail = () => { clearTimeout(timeout); script.remove(); reject(new Error('Page script unavailable')); };
      const timeout = setTimeout(fail, 10000);
      script.onload = () => { clearTimeout(timeout); resolve(); }; script.onerror = fail;
      document.head.append(script);
    });
    const record = {src: url, loaded};
    scripts.set(key, record);
    loaded.catch(() => { if (scripts.get(key) === record) scripts.delete(key); });
    return loaded;
  }

  async function loadStyles(page, signal) {
    for (const source of page.querySelectorAll('head link[rel="stylesheet"][href]')) {
      const url = new URL(source.getAttribute('href'), location.href).href;
      const current = [...document.querySelectorAll('link[rel="stylesheet"][href]')]
        .find(link => assetKey(link.href) === assetKey(url));
      if (current?.href === url) continue;
      signal.throwIfAborted();
      await new Promise((resolve, reject) => {
        const link = document.importNode(source, true);
        const fail = () => {
          clearTimeout(timeout);
          signal.removeEventListener('abort', fail);
          link.remove();
          reject(new Error('Page stylesheet unavailable'));
        };
        const timeout = setTimeout(fail, 10000);
        signal.addEventListener('abort', fail, {once: true});
        link.onerror = fail;
        link.onload = () => {
          clearTimeout(timeout);
          signal.removeEventListener('abort', fail);
          current?.remove();
          resolve();
        };
        document.head.append(link);
      });
    }
  }

  async function loadScripts(page, signal, modules) {
    // Dynamic scripts with async=false download in parallel and execute strictly in DOM insertion order.
    const pending = [];
    for (const source of page.querySelectorAll('head script[src]')) {
      if ((source.type === 'module') !== modules) continue;
      signal.throwIfAborted();
      if (!source.dataset.includes) {
        pending.push(loadScript(source));
      } else {
        // Install missing shared scripts once; refresh only the bundle's
        // explicitly replaceable page code when its version changes.
        const version = new URL(source.src, location.href).search;
        const refreshable = (source.dataset.pageScripts || '').split(' ');
        for (const path of bundledScripts(source)) {
          signal.throwIfAborted();
          const script = document.createElement('script');
          script.src = path + version;
          if (refreshable.includes(path.slice('/static/'.length, -'.js'.length)))
            script.setAttribute('data-page-script', '');
          pending.push(loadScript(script));
        }
      }
    }
    if (pending.length) await Promise.all(pending);
  }

  window.loadHomeScripts = async (sources, version, active) => {
    assetMaps();
    if (!active()) return;
    const pending = sources.map(file => {
      const script = document.createElement('script');
      script.src = '/static/' + file + '.js?v=' + encodeURIComponent(version);
      script.setAttribute('data-page-script', '');
      return loadScript(script);
    });
    if (pending.length) await Promise.all(pending);
  };

  window.refreshHomePage = () => {
    const controller = new AbortController();
    const cancel = () => controller.abort();
    window.navigation?.addEventListener('navigate', cancel, {once: true});
    window.addEventListener('pagehide', cancel, {once: true});
    return showPage({destination: {url: location.href}, info: {refresh: true}, signal: controller.signal})
      .finally(() => {
        window.navigation?.removeEventListener('navigate', cancel);
        window.removeEventListener('pagehide', cancel);
      });
  };

  function updateNavigation(page) {
    const nav = document.querySelector('.topbar nav');
    const incomingNav = page.querySelector('.topbar nav');
    if (nav && incomingNav) nav.dataset.guestActive = incomingNav.dataset.guestActive;
    const incomingLinks = [...page.querySelectorAll('.topbar nav a[href]')];
    for (const link of document.querySelectorAll('.topbar nav a[href]')) {
      // Guest music and its Tools entry share a URL, but not their visibility.
      const next = incomingLinks.find(candidate =>
        candidate.getAttribute('href') === link.getAttribute('href')
        && candidate.classList.contains('guest-nav-link') === link.classList.contains('guest-nav-link'));
      link.classList.toggle('active', !!next?.classList.contains('active'));
      if (next) link.hidden = next.hidden;
      const current = next?.getAttribute('aria-current');
      if (current) link.setAttribute('aria-current', current);
      else link.removeAttribute('aria-current');
    }
    document.querySelector('.tools-btn')?.classList.toggle('active',
      !!page.querySelector('.tools-btn.active'));
    const search = document.querySelector('.topbar .omni');
    if (search) search.hidden = !page.querySelector('.topbar .omni');
    (pageBodyClasses || [...document.body.classList]).forEach(name => document.body.classList.remove(name));
    pageBodyClasses = [...page.body.classList];
    pageBodyClasses.forEach(name => document.body.classList.add(name));
    document.body.classList.toggle('app-standalone', !page.querySelector('.topbar'));
    document.documentElement.className = page.documentElement.className;
    document.title = page.title;
    window.syncTopbarH?.();
  }

  function hasPersistentMedia() {
    const state = window.playbackController?.state?.();
    const localAudio = state?.entry?.source === 'local' && state.paused === false;
    const audio = document.querySelector('audio');
    const elementPlaying = !!audio && !audio.paused && !audio.ended;
    const tvActive = !!window.tvPlaybackControls?.active?.();
    return localAudio || elementPlaying || tvActive;
  }

  async function showPage(event) {
    if (event.info?.recovery && writes.size) { recoverPage(event.destination.url); return; }
    const request = {};
    activePage = request;
    const previous = renderedUrl;
    let swapped = false;
    const main = document.getElementById('app-page');
    if (!event.info?.recovery) main.setAttribute('aria-busy', 'true');
    try {
      const requestUrl = new URL(event.destination.url);
      if (!event.formData && requestUrl.pathname === '/' && requestUrl.hash) {
        const anchor = requestUrl.hash.slice(1);
        if (!requestUrl.searchParams.has('panel'))
          requestUrl.searchParams.set('panel', anchor.startsWith('gen-') ? 'directions' : anchor);
      }
      const response = await fetch(requestUrl, {
        signal: event.signal, cache: 'no-store', headers: {Accept: 'text/html', 'X-App-Nav': '1'},
        ...(event.formData ? {method: 'POST', body: event.formData} : {}),
      });
      if (!response.ok) throw Object.assign(new Error('Page unavailable'), {httpStatus: response.status});
      if (!response.headers.get('Content-Type')?.includes('text/html'))
        throw Object.assign(new Error('Unexpected page response'), {httpStatus: response.status});
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const currentAssets = document.querySelector('meta[name="app-asset-version"]')?.content;
      const nextAssets = page.querySelector('meta[name="app-asset-version"]')?.content;
      const currentShell = document.querySelector('meta[name="app-shell-version"]')?.content;
      const nextShell = page.querySelector('meta[name="app-shell-version"]')?.content;
      const destination = new URL(response.redirected ? response.url : event.destination.url, location.href);
      const shellChanged = !!currentShell && !!nextShell && currentShell !== nextShell;
      const assetsChanged = !!currentAssets && !!nextAssets && currentAssets !== nextAssets;
      const brandReload = !!(event.info?.brand || event.sourceElement?.closest?.('a.brand'));
      if (!event.formData && !hasPersistentMedia() && (shellChanged || (brandReload && assetsChanged))) {
        // Reload the document when persistent shell scripts changed (or on an
        // explicit logo click after any asset update) so normal navigation
        // picks up the new JS runtime without requiring a hard refresh.
        const target = destination.href;
        setTimeout(() => {
          if (target === location.href) location.reload();
          else if (event.info?.refresh) location.replace(target);
          else location.assign(target);
        }, 0);
        return;
      }
      await loadAssets(page, event.signal);
      let next = page.querySelector('#app-page');
      if (!next) {
        // Standalone recap and generation screens still share the same player.
        page.querySelectorAll('body script[data-persistent]').forEach(script => script.remove());
        next = page.createElement('main'); next.id = 'app-page';
        next.append(...page.body.childNodes);
      }
      event.signal.throwIfAborted();
      // A quiet refresh can have started before a new save. Let that action
      // settle on its original controls before reconciling the page again.
      if (event.info?.recovery && writes.size) { recoverPage(event.destination.url); return; }
      const current = new URL(previous);
      const state = event.info?.refresh && !event.formData
        && destination.pathname === current.pathname && destination.search === current.search ? {} : null;
      window.dispatchEvent(new CustomEvent('app-page-leaving', {detail: {state}}));
      document.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
      updateNavigation(page);
      window.dispatchEvent(new CustomEvent('setup-needed', {
        detail: page.querySelector('.setup-status')?.dataset.setupPending === 'true',
      }));
      renderedUrl = response.redirected ? response.url : event.destination.url;
      if (response.redirected || event.info?.recovery) history.replaceState(history.state, '', renderedUrl);
      // Dispose page scopes while their full subtree is still intact. HTMX
      // clears descendants before Alpine's removal observer can walk them;
      // teleported panels and page timers would otherwise survive the swap.
      // Server-rendered index rows marked x-ignore hold no scopes or listeners
      // of their own. Drop them first so neither teardown visits every cell.
      main.querySelectorAll('[x-ignore]').forEach(rows => rows.replaceChildren());
      Alpine.destroyTree(main);
      const assetMeta = document.querySelector('meta[name="app-asset-version"]');
      if (nextAssets && assetMeta) assetMeta.content = nextAssets;
      // Move static x-ignore rows aside before htmx.swap so HTMX does not
      // serialize, re-parse, or walk tens of thousands of static table cells.
      const staticContainers = root => [...(root?.querySelectorAll('[x-ignore]') || [])]
        .filter(container => !container.parentElement?.closest('[x-ignore]'));
      const deferred = staticContainers(next).map(container => {
        const fragment = document.createDocumentFragment();
        fragment.append(...container.childNodes);
        return fragment;
      });
      const replacement = document.importNode(next, true);
      main.replaceWith(replacement);
      staticContainers(replacement).forEach((container, index) => {
        if (deferred[index]) container.append(deferred[index]);
      });
      for (const oldScript of replacement.querySelectorAll('script')) {
        if (oldScript.type && oldScript.type !== 'text/javascript' && oldScript.type !== 'module') continue;
        const fresh = document.createElement('script');
        for (const attr of oldScript.attributes) fresh.setAttribute(attr.name, attr.value);
        fresh.textContent = oldScript.textContent;
        oldScript.replaceWith(fresh);
      }
      htmx.process(replacement);
      htmx.trigger(replacement, 'htmx:afterSwap', {target: replacement});
      htmx.trigger(replacement, 'htmx:afterSettle', {target: replacement});
      await Alpine.nextTick();
      swapped = true;
      // A newly opened page starts at the top as soon as its content appears.
      // CSS smooth scrolling must not animate it up from the previous page.
      // Leave history restoration, fragment targets and quiet refreshes alone.
      if (['push', 'replace'].includes(event.navigationType) && !event.info?.refresh && !destination.hash)
        window.scrollTo({top: 0, left: 0, behavior: 'instant'});
      // A document opened in the library has not mounted Home's persistent
      // TV player yet. Install it on first entry; later visits retain its
      // iframe and browsing context outside the replaceable page subtree.
      const tv = page.querySelector('body > .tv-session');
      if (tv && !document.querySelector('body > .tv-session')) {
        document.body.append(document.importNode(tv, true));
        await Alpine.nextTick();
      }
      window.dispatchEvent(new CustomEvent('app-page-changed', {detail: {state}}));
      // The persistent player card also needs to update its Back to source link.
      window.dispatchEvent(new Event('hashchange'));
      // Modules can bind directly to their page DOM, like a deferred module on
      // a normal document load. Classic Alpine factories load before the swap.
      await loadScripts(page, event.signal, true);
      cancelRecovery();
    } catch (error) {
      if (event.signal.aborted) return;
      if (!swapped) {
        renderedUrl = previous;
        history.replaceState(history.state, '', previous);
      }
      window.dispatchEvent(new Event('app-page-changed'));
      // A failed write is never replayed: reconcile the last usable page.
      // Ordinary HTTP rejections stay rejected; only transient reads retry.
      if (event.formData || !error.httpStatus || error.httpStatus >= 500 || error.httpStatus === 429)
        recoverPage(event.formData ? previous : event.destination.url);
      else cancelRecovery();
      console.debug('[Navigation] page unavailable', error);
    } finally {
      if (activePage === request) {
        activePage = null;
        document.getElementById('app-page')?.removeAttribute('aria-busy');
      }
    }
  }

  document.addEventListener('alpine:initialized', () => {
    if (!document.querySelector('[data-read-recovery]')) return;
    const controller = new AbortController();
    const cancel = () => controller.abort();
    window.addEventListener('pagehide', cancel, {once: true});
    window.navigation?.addEventListener('navigate', cancel, {once: true});
    showPage({destination: {url: location.href}, signal: controller.signal})
      .finally(() => {
        window.removeEventListener('pagehide', cancel);
        window.navigation?.removeEventListener('navigate', cancel);
      });
  });

  window.addEventListener('app-request-failed', event => {
    // Navigation, JSON controls and background polls own their reads. Only
    // uncertain fragment writes request page reconciliation here; a failed
    // status poll must never replace an unrelated form or interaction.
    if (!event.detail.reconcile || activePage || recovery) return;
    recoverPage(renderedUrl);
  });
  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey
        || event.ctrlKey || event.shiftKey || event.altKey) return;
    const brand = event.target.closest?.('.topbar a.brand[href="/"]');
    if (!brand || location.pathname !== '/') return;
    // Home tabs keep #panel hashes in the URL; without intercepting here,
    // clicking the logo on /#radio is treated as a same-document hash removal
    // and never fetches / to detect updated assets.
    event.preventDefault();
    if (window.navigation) {
      navigation.navigate('/', {history: 'replace', info: {refresh: true, brand: true}});
    } else {
      location.assign('/');
    }
  });

  if (!window.navigation) return;
  navigation.addEventListener('navigate', event => {
    if (!document.getElementById('app-page') || !event.canIntercept || event.hashChange
        || event.downloadRequest !== null || event.navigationType === 'reload') return;
    // Existing panels use pushState/replaceState for local filters. Let those
    // update their own DOM; actual document navigation and traversal use fetch.
    if (event.destination.sameDocument && !event.formData && !event.info?.refresh
        && ['push', 'replace'].includes(event.navigationType)) {
      renderedUrl = event.destination.url;
      return;
    }
    cancelRecovery();
    event.intercept({handler: () => showPage(event)});
  });

  document.addEventListener('htmx:beforeOnLoad', event => {
    const xhr = event.detail.xhr;
    const refresh = xhr.getResponseHeader('HX-Refresh') === 'true';
    const redirect = xhr.getResponseHeader('HX-Redirect');
    if (!refresh && !redirect) return;
    const url = new URL(redirect || location.href, location.href);
    if (url.origin !== location.origin) return;
    event.preventDefault();
    // Cancelling beforeOnLoad also skips HTMX's response-header events.
    // Deliver them before navigating so confirmed saves can retire their
    // launch window and duplicate-save guard when the new page is ready.
    const trigger = xhr.getResponseHeader('HX-Trigger');
    if (trigger) {
      if (trigger.trim().startsWith('{')) {
        for (const [name, value] of Object.entries(JSON.parse(trigger))) {
          const detail = value !== null && typeof value === 'object' ? value : {value};
          htmx.trigger(detail.target || event.detail.elt, name, detail);
        }
      } else {
        for (const name of trigger.split(',')) htmx.trigger(event.detail.elt, name.trim(), []);
      }
    }
    navigation.navigate(url.href, {history: refresh ? 'replace' : 'auto', info: {refresh: true}});
  });
})();
