// Road Trip recipe form: chip inputs for their-artists / their-genres,
// a mine/theirs split slider, and an hours+minutes length pair. Genre suggestions reuse the same
// fetch-once-then-filter-client-side cache as genrePicker() (the taxonomy is small and static);
// artist suggestions can't be cached that way, so they're a debounced server search instead.
// The Road Trip recipe editor. Server-rendered pre-filled (the recipe currently on screen), and it
// steers that recipe's live draft: chip and slider changes submit themselves, so the form works as a
// control panel rather than a one-shot create dialog. Text fields wait for Apply, so the re-render a
// submit triggers can't pull the field out from under you mid-word.
const _rtArtistThumbs = {};

function roadTripBalance(rows, independent = false) {
  const shares = rows.map(row => row.balance_pct);
  return {
    shares,
    error: '',
    savedShares: [...shares],
    dragBase: null,
    requestFailed(event) {
      this.shares = [...this.savedShares];
      this.dragBase = null;
      this.error = 'The balance could not be confirmed. Check your route before trying again.';
    },
    rebalance(index, value) {
      const pct = Math.max(0, Math.min(100, Math.round(Number(value))));
      if (independent) {
        this.shares[index] = pct;
        return;
      }
      if (!this.dragBase) this.dragBase = [...this.shares];
      const others = this.dragBase.map((share, i) => ({ i, share })).filter(row => row.i !== index);
      const total = others.reduce((sum, row) => sum + row.share, 0);
      others.forEach(row => {
        row.raw = (100 - pct) * (total ? row.share / total : 1 / others.length);
        row.pct = Math.floor(row.raw);
      });
      // Apportion rounding leftovers so the visible percentages add up to exactly 100.
      let left = 100 - pct - others.reduce((sum, row) => sum + row.pct, 0);
      others.sort((a, b) => (b.raw - b.pct) - (a.raw - a.pct));
      others.forEach(row => { if (left > 0) { row.pct++; left--; } });
      this.shares[index] = pct;
      others.forEach(row => { this.shares[row.i] = row.pct; });
    },
  };
}

function roadTripScreen(initialDrawer) {
  return {
    activeDrawer: initialDrawer,
    passengerMode: 'artist',
    ownMode: 'boost',
    requests: [],
    editors: [],
    revision: 0,
    progressRequests: new WeakMap(),
    buildRequests: new WeakSet(),
    lookups: 0,
    error: '',
    get anyPending() { return this.lookups > 0 || this.requests.length > 0; },
    get loading() { return this.requests.some(request => request.blocking); },
    saveRecovery(event) {
      if (event.detail?.state) event.detail.state.roadTripScreen = {
        error: this.error,
        drawer: this.activeDrawer,
        passengerMode: this.passengerMode,
        ownMode: this.ownMode,
      };
    },
    restoreRecovery(event) {
      const state = event.detail?.state?.roadTripScreen;
      if (!state) return;
      this.error = state.error;
      this.activeDrawer = state.drawer;
      this.passengerMode = state.passengerMode || 'artist';
      this.ownMode = state.ownMode || 'boost';
    },
    get loadingMessage() {
      const blocking = this.requests.filter(request => request.blocking);
      return blocking.at(-1)?.message || 'Preparing your playlist…';
    },
    requestStarted(event) {
      const detail = event.detail;
      if (detail.target?.id !== 'road-trip-body') return;
      const path = detail.requestConfig?.path || '';
      if (detail.requestConfig?.verb === 'get') {
        // A background poll must not supersede an explicit route selection.
        // Cancel beforeSend, where the shared recovery owner advances freshness.
        if (this.anyPending) { event.preventDefault(); return; }
        this.progressRequests.set(detail.xhr, this.revision);
        return;
      }
      this.revision++;
      const isBuild = path.endsWith('/build')
        || (path === '/road_trip/recipes' && (detail.requestConfig?.parameters?.build === '1'
          || detail.elt?.querySelector?.('[name=build]')?.value === '1'));
      if (isBuild) this.buildRequests.add(detail.xhr);
      const message = path.endsWith('/save') ? 'Saving your playlist to YouTube…'
        : isBuild ? 'Preparing your playlist…' : 'Updating your route…';
      this.error = '';
      this.requests.push({ xhr: detail.xhr, message, saving: path.endsWith('/save'), blocking: isBuild });
    },
    requestFinished(event) {
      const request = this.requests.find(request => request.xhr === event.detail.xhr);
      if (!request) return;
      this.requests = this.requests.filter(request => request.xhr !== event.detail.xhr);
      // HTMX emits afterRequest first for transport failures/timeouts, without
      // detail.failed. Status zero already identifies that terminal failure;
      // the later sendError/timeout event arrives after this request is removed.
      if (event.detail.failed || event.detail.xhr.status === 0 || event.type !== 'htmx:afterRequest') {
        this.error = request.saving
          ? 'The save could not be confirmed. Check YouTube Music before trying again.'
          : 'The request could not be completed. Check your route before trying again.';
      }
    },
    beforeSwap(event) {
      const detail = event.detail;
      if (detail.target?.id !== 'road-trip-body' || detail.requestConfig?.verb !== 'get') return;
      // Edits belong to the persistent screen before their debounce starts a request.
      // A poll or initial draft load started before a user action stays obsolete afterward.
      const dirty = this.editors.some(editor => editor.owner.isConnected && editor.pending());
      const otherLoading = this.lookups > 0 || this.requests.some(request => request.xhr !== detail.xhr);
      if (otherLoading || dirty || this.progressRequests.get(detail.xhr) !== this.revision) {
        detail.shouldSwap = false;
      }
    },
    showBuiltPlaylist(event) {
      // Keep editor steps collapsed after an explicit build.
      const {target, requestConfig, xhr} = event.detail;
      const path = requestConfig?.path || '';
      if (target?.id !== 'road-trip-body') return;
      if (!path.endsWith('/build') && !this.buildRequests.has(xhr)) return;
      const error = target.querySelector(':scope > .rt-error');
      if (error) {
        this.$nextTick(() => error.scrollIntoView({block: 'nearest'}));
        return;
      }
      const header = target.querySelector('.rt-draft-head');
      if (!header) return;
      this.activeDrawer = null;
      this.$nextTick(() => header.scrollIntoView({block: 'start'}));
    },
    editorChanged(event) {
      const {owner, pending} = event.detail;
      this.editors = this.editors.filter(editor => editor.owner !== owner && editor.owner.isConnected);
      if (pending) this.editors.push({owner, pending});
    },
    lookupChanged(event) {
      this.lookups = Math.max(0, this.lookups + (event.detail.pending ? 1 : -1));
      if (event.detail.pending) this.error = '';
    },
  };
}

function roadTripForm(initial, context) {
  initial = initial || {};
  context = context || {};
  const mins = initial.target_minutes != null ? initial.target_minutes : 60;
  return {
    id: initial.id || null,
    name: initial.name || '',
    renaming: false,
    ownPct: initial.own_pct != null ? initial.own_pct : 50,   // an even split to start
    // 0 = the lesser-played corners of the taste model, 100 = the most-played favorites.
    familiarity: initial.familiarity_pct != null ? initial.familiarity_pct : 50,
    hours: Math.floor(mins / 60),
    minutes: mins % 60,
    artists: initial.artist_refs ? Object.keys(initial.artist_refs) : (initial.artists || []),
    artistLabels: Object.fromEntries(Object.entries(initial.artist_refs || {})
      .map(([key, artist]) => [key, artist.name])),
    artistThumbs: Object.assign({}, context.artist_thumbnails || {}),
    genres: initial.genres || [],
    broadGenres: initial.broad_genres || [],
    artistOwnedGenres: context.artist_owned_genres || [],
    artistGenres: Object.fromEntries(Object.entries(context.artist_contexts || {})
      .map(([name, facts]) => [name, facts.genre || ''])),
    blendPct: context.blend_available ? 33 : 0,
    get yoursPct() { return Math.round(this.ownPct * (100 - this.blendPct) / 100); },
    get theirsPct() { return 100 - this.blendPct - this.yoursPct; },
    blacklist: initial.blacklist_genres || [],
    artistWeights: {}, genreShares: {}, genreDragBase: null, pinnedTargets: {},
    ownGenres: [], ownGenreShares: {}, ownGenreDragBase: null, ownPinnedTargets: {},
    steerTimer: null,
    artistQuery: '', artistSuggestions: [], artistTimer: null,
    genreOpts: [], genreQuery: '', blacklistQuery: '', ownGenreQuery: '',
    formElement: null,
    disposed: false,
    editorScreen: null,
    editorOwner: null,
    savedValues: '',
    recoveryFields: ['name', 'renaming', 'ownPct', 'familiarity', 'hours', 'minutes',
      'artists', 'artistLabels', 'artistThumbs', 'genres', 'broadGenres', 'artistGenres', 'blendPct',
      'blacklist', 'artistWeights', 'genreShares', 'pinnedTargets',
      'ownGenres', 'ownGenreShares', 'ownPinnedTargets',
      'artistQuery', 'genreQuery', 'blacklistQuery', 'ownGenreQuery', 'savedValues'],
    valuesSignature() {
      return JSON.stringify([this.name, this.ownPct, this.familiarity, this.hours, this.minutes,
        this.artists, this.genres, this.broadGenres, this.blacklist]);
    },
    pendingEdits() {
      const focused = document.activeElement;
      return !!this.steerTimer || this.valuesSignature() !== this.savedValues || this.renaming
        || !!(this.artistQuery || this.genreQuery || this.blacklistQuery || this.ownGenreQuery)
        || (this.formElement?.contains(focused) && focused.matches('input:not([type="hidden"]):not([type="range"]):not(:disabled)'));
    },
    reportEditor(pending) {
      this.editorScreen?.dispatchEvent(new CustomEvent('road-trip-editor', {
        detail: {owner: this.editorOwner, pending},
      }));
    },
    destroy() {
      this.disposed = true;
      clearTimeout(this.artistTimer); clearTimeout(this.steerTimer);
      this.reportEditor(null);
      window.removeEventListener('app-page-leaving', this._saveRecovery);
      window.removeEventListener('app-page-changed', this._restoreRecovery);
      this.editorScreen = null;
      this.formElement = null;
    },
    init() {
      // Suggestion buttons disappear after selection. Keep the form from the component root,
      // since their delayed saves cannot resolve $refs through a detached suggestion element.
      this.formElement = this.$el.querySelector('form');
      this.editorOwner = this.$el;
      this._syncPrebuildGenres();
      this.savedValues = this.valuesSignature();
      this.editorScreen = this.$el.closest('[data-road-trip-screen]');
      this._saveRecovery = event => {
        if (event.detail?.state) event.detail.state.roadTripEditor = {id: this.id,
          values: JSON.parse(JSON.stringify(Object.fromEntries(this.recoveryFields.map(key => [key, this[key]]))))};
      };
      this._restoreRecovery = event => {
        const draft = event.detail?.state?.roadTripEditor;
        if (draft && draft.id === this.id) Object.assign(this, draft.values);
      };
      window.addEventListener('app-page-leaving', this._saveRecovery);
      window.addEventListener('app-page-changed', this._restoreRecovery);
      this.reportEditor(() => this.pendingEdits());
      Object.entries(this.artistThumbs).forEach(([key, url]) => {
        if (!url) return;
        _rtArtistThumbs[key] = url;
        const label = this.artistLabels[key];
        if (label) _rtArtistThumbs[label.toLowerCase()] = url;
      });
      const missing = this.artists.filter(name => !this.artistGenres[name]);
      if (missing.length) this.loadArtistGenres(missing);
    },
    loadArtistGenres(names) {
      const list = [...new Set((names || []).filter(Boolean))];
      if (!list.length) return Promise.resolve({});
      if (list.length === 1) return this.loadArtistGenre(list[0]).then(g => ({ [list[0]]: g }));
      const qs = list.map(n => 'name=' + encodeURIComponent(n)).join('&');
      return fetch('/road_trip/artist_genres?' + qs, { signal: AbortSignal.timeout(30000) })
        .then(r => r.json()).then(d => {
          const genres = d.genres || {};
          for (const [name, genre] of Object.entries(genres)) {
            if (genre && this.artists.includes(name)) this.artistGenres[name] = genre;
          }
          return genres;
        }).catch(() => ({}));
    },
    loadArtistGenre(name) {
      return fetch('/road_trip/artist_genre?name=' + encodeURIComponent(name),
        { signal: AbortSignal.timeout(30000) })
        .then(r => r.json()).then(d => {
          if (d.genre && this.artists.includes(name)) this.artistGenres[name] = d.genre;
          return d.genre || '';
        }).catch(() => '');
    },
    artistLabel(key) { return this.artistLabels[key] || key; },
    artistThumb(key) {
      return this.artistThumbs[key] || _rtArtistThumbs[key]
        || _rtArtistThumbs[(this.artistLabel(key) || '').toLowerCase()] || '';
    },
    genreArtists(genre) {
      const key = value => (value || '').toLowerCase().replace(/[^a-z0-9]/g, '');
      return this.artists.filter(name => key(this.artistGenres[name]) === key(genre))
        .map(name => this.artistLabel(name));
    },
    genreName(genre) { return this.genreOpts.find(o => o.name === genre)?.label || genre; },
    genreLabel(genre) {
      const artists = this.genreArtists(genre);
      return this.genreName(genre) + (artists.length ? ' like ' + artists.join(', ') : '');
    },
    loadGenres() {
      window.tcGenres('/home/genres').then(d => { this.genreOpts = d.options || []; }).catch(() => {});
    },
    genreSuggest(query) {
      const q = query.trim().toLowerCase();
      if (!q) return [];
      const matches = this.genreOpts.filter(o => (o.name + ' ' + (o.label || '')).toLowerCase().includes(q));
      // Keep an exact genre reachable even when many subgenres contain its name.
      const exact = matches.find(o => o.name.toLowerCase() === q);
      return (exact ? [exact, ...matches.filter(o => o !== exact)] : matches).slice(0, 8);
    },
    artistWeight(key) { return this.artistWeights[key] ?? 50; },
    setArtistWeight(key, value) {
      const pct = Math.max(0, Math.min(100, Math.round(Number(value))));
      this.artistWeights[key] = pct;
      this.pinnedTargets['artist:' + key] = pct / 100;
    },
    prebuildGenreRows() {
      return [
        ...this.genres.map(g => ({ key: 'genre:' + g, name: g, broad: false })),
        ...this.broadGenres.map(g => ({ key: 'genre:broad:' + g, name: g, broad: true })),
      ];
    },
    _syncGenreGroup(rows, shares, pinnedTargets, prefix) {
      const keys = new Set(rows.map(r => r.key));
      Object.keys(shares).forEach(k => { if (!keys.has(k)) delete shares[k]; });
      Object.keys(pinnedTargets).forEach(k => { if (k.startsWith(prefix) && !keys.has(k)) delete pinnedTargets[k]; });
      if (!rows.length) return;
      const hasPin = Object.keys(pinnedTargets).some(k => k.startsWith(prefix));
      const weights = rows.map(r => ({
        key: r.key,
        weight: hasPin ? (shares[r.key] ?? (100 / rows.length)) : 1,
      }));
      const total = weights.reduce((sum, item) => sum + item.weight, 0);
      weights.forEach(item => {
        item.raw = 100 * (total ? item.weight / total : 1 / weights.length);
        item.pct = Math.floor(item.raw);
      });
      let left = 100 - weights.reduce((sum, item) => sum + item.pct, 0);
      [...weights].sort((a, b) => (b.raw - b.pct) - (a.raw - a.pct))
        .forEach(item => { if (left > 0) { item.pct++; left--; } });
      weights.forEach(item => { shares[item.key] = item.pct; });
      if (hasPin) weights.forEach(item => { pinnedTargets[item.key] = item.pct / 100; });
    },
    _rebalanceGenreGroup(rows, shares, dragBase, pinnedTargets, key, value) {
      const base = dragBase || Object.fromEntries(rows.map(r => [r.key, shares[r.key] ?? 0]));
      const pct = Math.max(0, Math.min(100, Math.round(Number(value))));
      const others = rows.filter(r => r.key !== key).map(r => ({ key: r.key, share: base[r.key] ?? 0 }));
      const total = others.reduce((sum, item) => sum + item.share, 0);
      others.forEach(item => {
        item.raw = (100 - pct) * (total ? item.share / total : 1 / others.length);
        item.pct = Math.floor(item.raw);
      });
      let left = 100 - pct - others.reduce((sum, item) => sum + item.pct, 0);
      others.sort((a, b) => (b.raw - b.pct) - (a.raw - a.pct));
      others.forEach(item => { if (left > 0) { item.pct++; left--; } });
      shares[key] = pct;
      others.forEach(item => { shares[item.key] = item.pct; });
      rows.forEach(r => { pinnedTargets[r.key] = (shares[r.key] ?? 0) / 100; });
      return base;
    },
    _syncPrebuildGenres() {
      this.genreDragBase = null;
      this._syncGenreGroup(this.prebuildGenreRows(), this.genreShares, this.pinnedTargets, 'genre:');
    },
    genreShare(key) { return this.genreShares[key] ?? 0; },
    rebalancePrebuildGenre(key, value) {
      this.genreDragBase = this._rebalanceGenreGroup(
        this.prebuildGenreRows(), this.genreShares, this.genreDragBase, this.pinnedTargets, key, value);
    },
    prebuildOwnGenreRows() {
      return this.ownGenres.map(g => ({ key: 'mine:genre:' + g, name: g }));
    },
    _syncPrebuildOwnGenres() {
      this.ownGenreDragBase = null;
      const rows = this.prebuildOwnGenreRows();
      this._syncGenreGroup(rows, this.ownGenreShares, this.ownPinnedTargets, 'mine:genre:');
      rows.forEach(r => { this.ownPinnedTargets[r.key] = (this.ownGenreShares[r.key] ?? 0) / 100; });
    },
    ownGenreShare(key) { return this.ownGenreShares[key] ?? 0; },
    rebalancePrebuildOwnGenre(key, value) {
      this.ownGenreDragBase = this._rebalanceGenreGroup(
        this.prebuildOwnGenreRows(), this.ownGenreShares, this.ownGenreDragBase, this.ownPinnedTargets, key, value);
    },
    addPrebuildOwnGenre(name) {
      if (!this.ownGenres.some(g => this._matchesGenre(g, name))) this.ownGenres.push(name);
      this._syncPrebuildOwnGenres();
      this.ownGenreQuery = '';
    },
    removePrebuildOwnGenre(name) {
      this.ownGenres = this.ownGenres.filter(g => !this._matchesGenre(g, name));
      this._syncPrebuildOwnGenres();
    },
    addGenre(name) {
      const artistOwned = this.genreArtists(name).length > 0
        || this.genreArtists(this.genreName(name)).length > 0
        || this.artistOwnedGenres.some(g => this._matchesGenre(g, name));
      if (artistOwned) {
        if (!this.broadGenres.some(g => this._matchesGenre(g, name))) this.broadGenres.push(name);
      } else if (!this.genres.some(g => this._matchesGenre(g, name))) {
        this.genres.push(name);
      }
      this._syncPrebuildGenres();
      this.genreQuery = ''; this.steer();
    },
    _matchesGenre(stored, name) {
      const needle = (name || '').trim().toLowerCase();
      return !!needle && (stored.toLowerCase() === needle || this.genreName(stored).toLowerCase() === needle);
    },
    hasGenre(name) { return this.genres.some(g => this._matchesGenre(g, name)); },
    removeGenre(name) { this.genres = this.genres.filter(g => g !== name); this._syncPrebuildGenres(); this.steer(); },
    removeBroadGenre(name) { this.broadGenres = this.broadGenres.filter(g => !this._matchesGenre(g, name)); this._syncPrebuildGenres(); this.steer(); },
    removeGenreByName(name, recipeId) {
      const before = this.genres.length;
      this.genres = this.genres.filter(g => !this._matchesGenre(g, name));
      if (this.genres.length !== before) { this.steer(); return; }
      if (recipeId && window.htmx) {
        htmx.ajax('POST', '/road_trip/draft/' + recipeId + '/tilt', {
          target: '#road-trip-body', swap: 'innerHTML',
          values: { party: 'theirs', axis: 'genre:' + name, share: '0' },
        });
      }
    },
    addBlacklist(name) {
      if (!this.blacklist.includes(name)) this.blacklist.push(name);
      this.blacklistQuery = ''; this.steer();
    },
    removeBlacklist(name) { this.blacklist = this.blacklist.filter(g => g !== name); this.steer(); },
    addOwnGenre(name, recipeId) {
      this.ownGenreQuery = '';
      if (!recipeId || !window.htmx) return;
      htmx.ajax('POST', '/road_trip/draft/' + recipeId + '/tilt', {
        target: '#road-trip-body', swap: 'innerHTML',
        values: { party: 'mine', axis: 'genre:' + name, share: '20' },
      });
    },
    searchArtists() {
      clearTimeout(this.artistTimer);
      const q = this.artistQuery.trim();
      if (!q) { this.artistSuggestions = []; return; }
      this.artistTimer = setTimeout(() => {
        fetch('/road_trip/autocomplete/artists?q=' + encodeURIComponent(q))
          .then(r => r.json()).then(d => {
            this.artistSuggestions = (d.results || []).map(item =>
              typeof item === 'string' ? { key: item, name: item } : item);
          }).catch(() => {});
      }, 250);
    },
    // Keep the artist-to-genre link visible in the chip and slider while discovery is pending.
    // The steer waits for the genre lookup so both additions arrive in one request.
    addArtist({ key: name, name: label, thumbnail }) {
      this.artistLabels[name] = label;
      if (thumbnail) {
        this.artistThumbs[name] = thumbnail;
        _rtArtistThumbs[name] = thumbnail;
        if (label) _rtArtistThumbs[label.toLowerCase()] = thumbnail;
      }
      if (!this.artists.includes(name)) this.artists.push(name);
      this.artistQuery = ''; this.artistSuggestions = [];
      // Keep completion attached to the persistent screen even if a draft poll replaces this
      // editor while the lookup is pending. A detached component must still release its loader.
      const screen = this.$el.closest('[data-road-trip-screen]');
      const lookupChanged = pending => screen?.dispatchEvent(new CustomEvent('road-trip-lookup',
        { detail: { pending } }));
      lookupChanged(true);
      this.loadArtistGenre(name)
        .then(genre => {
          if (!this.artists.includes(name) || !genre) return;
          const otherOwns = this.artists.some(a => a !== name && this._matchesGenre(this.artistGenres[a] || '', genre));
          const hadExplicit = this.genres.some(g => this._matchesGenre(g, genre));
          if (hadExplicit && !otherOwns && !this.broadGenres.some(g => this._matchesGenre(g, genre))) {
            this.broadGenres.push(genre);
          } else if (!hadExplicit) {
            this.genres.push(genre);
          }
          this._syncPrebuildGenres();
        })
        .finally(() => {
          if (!this.disposed && this.id) this.submit();
          lookupChanged(false);
        });
    },
    removeArtist(name) {
      this.artists = this.artists.filter(a => a !== name);
      delete this.artistWeights[name];
      delete this.pinnedTargets['artist:' + name];
      this.steer();
    },
    // Apply an edit to the recipe already on screen. Debounced, so tapping through a few chips or
    // dragging a slider sends one request rather than one per step. A recipe that has never been
    // saved waits for the button: it has no draft to steer yet.
    steer() {
      if (this.disposed || !this.id) return;
      clearTimeout(this.steerTimer);
      this.steerTimer = setTimeout(() => this.submit(), 350);
    },
    reset() {
      this.id = null; this.name = ''; this.artists = []; this.genres = []; this.broadGenres = []; this.blacklist = [];
      this.artistGenres = {}; this.artistLabels = {};
      this.artistWeights = {}; this.genreShares = {}; this.genreDragBase = null; this.pinnedTargets = {};
      this.ownGenres = []; this.ownGenreShares = {}; this.ownGenreDragBase = null; this.ownPinnedTargets = {};
      this.renaming = false;
      this.artistQuery = ''; this.genreQuery = ''; this.blacklistQuery = '';
      this.artistSuggestions = [];
    },
    submit(options = {}) {
      clearTimeout(this.steerTimer);
      this.steerTimer = null;
      const form = this.formElement;
      if (!form || !form.isConnected) return;
      const buildField = form.querySelector('[name=build]');
      if (buildField) buildField.value = options?.build ? '1' : '';
      const initialTargetsField = form.querySelector('[name=initial_targets]');
      if (initialTargetsField) {
        initialTargetsField.value = JSON.stringify({ ...this.pinnedTargets, ...this.ownPinnedTargets });
      }
      form.querySelector('[name=artists]').value = JSON.stringify(this.artists);
      form.querySelector('[name=genres]').value = JSON.stringify(this.genres);
      form.querySelector('[name=broad_genres]').value = JSON.stringify(this.broadGenres);
      form.querySelector('[name=blacklist_genres]').value = JSON.stringify(this.blacklist);
      form.querySelector('[name=target_minutes]').value = String(this.hours * 60 + this.minutes);
      htmx.trigger(form, 'roadtrip:submit');
    },
  };
}

