/* Taste Model page tabs, learning cards, and knob save status. */
function tastePage(){
  return {
    tab: 'overview',
    tabs: ['overview', 'groups', 'profile', 'vibes', 'generated', 'learning', 'patterns', 'health', 'feedback', 'settings', 'experiment'],
    settingsTab: 'main',
    settingsTabs: ['main', 'genres', 'features', 'learning', 'mix'],
    experimentTab: 'starting',
    experimentTabs: ['starting', 'preview'],
    init(){ this.readHash(); },
    revealCurrentTab(){
      this.$nextTick(() => revealTasteTab(document.getElementById('taste-' + this.tab + '-tab')));
    },
    readHash(){
      var [topic, subtopic] = location.hash.slice(1).split('/');
      if(!this.tabs.includes(topic)) return;
      if(topic === 'settings')
        this.settingsTab = this.settingsTabs.includes(subtopic) ? subtopic : 'main';
      if(topic === 'experiment')
        this.experimentTab = this.experimentTabs.includes(subtopic) ? subtopic : 'starting';
      this.select(topic, false);
    },
    selectSettings(topic){
      if(!this.settingsTabs.includes(topic)) return;
      this.settingsTab = topic;
      this.select('settings');
    },
    selectExperiment(topic){
      if(!this.experimentTabs.includes(topic)) return;
      this.experimentTab = topic;
      this.select('experiment');
    },
    select(topic, updateHash = true){
      this.tab = topic;
      var subtopic = '';
      if(topic === 'settings' && this.settingsTab !== 'main') subtopic = this.settingsTab;
      if(topic === 'experiment' && this.experimentTab !== 'starting') subtopic = this.experimentTab;
      if(updateHash) history.replaceState(null, '', '#' + topic + (subtopic ? '/' + subtopic : ''));
      this.$nextTick(() => {
        var ids = ['taste-' + topic + '-tab'];
        if(topic === 'settings') ids.push('taste-settings-' + this.settingsTab + '-tab');
        if(topic === 'experiment') ids.push('taste-experiment-' + this.experimentTab + '-tab');
        for(var id of ids) revealTasteTab(document.getElementById(id));
      });
    }
  };
}

function musicGroups(){
  return {
    query: '', sortKey: 'size', sortDir: -1,
    sortBy(key){
      this.sortDir = this.sortKey === key ? -this.sortDir : key === 'name' ? 1 : -1;
      this.sortKey = key;
    },
    sortDirection(key){
      return tcSortDirection(this.sortKey, this.sortDir, key);
    },
    ind(key){
      return tcSortIndicator(this.sortKey, this.sortDir, key);
    },
    orderGroups(body){
      const {sortKey, sortDir} = this;
      tcSortRows(body, Array.from(body.rows), (left, right) => {
        const a = left.dataset, b = right.dataset;
        const order = sortKey === 'name' ? a.name.localeCompare(b.name) : Number(a[sortKey]) - Number(b[sortKey]);
        return order * sortDir || a.name.localeCompare(b.name);
      });
    },
    matchesGroup(row){
      return row.dataset.search.includes(this.query.trim().toLocaleLowerCase());
    },
  };
}

function revealTasteTab(button){
  var bar = button && button.parentElement;
  if(!bar) return;
  var bounds = bar.getBoundingClientRect();
  var buttonBounds = button.getBoundingClientRect();
  var left = bounds.left + bar.clientLeft;
  var right = left + bar.clientWidth;
  if(buttonBounds.left < left) bar.scrollLeft -= Math.ceil(left - buttonBounds.left);
  else if(buttonBounds.right > right) bar.scrollLeft += Math.ceil(buttonBounds.right - right);
}

function moveTasteTab(event){
  var vertical = event.currentTarget.getAttribute('aria-orientation') === 'vertical';
  var previous = vertical ? 'ArrowUp' : 'ArrowLeft';
  var next = vertical ? 'ArrowDown' : 'ArrowRight';
  if(![previous, next, 'Home', 'End'].includes(event.key)) return;
  event.stopPropagation();
  var tabs = Array.from(event.currentTarget.querySelectorAll('[role="tab"]'));
  var index = tabs.indexOf(event.target);
  if(index < 0) return;
  event.preventDefault();
  if(event.key === 'Home') index = 0;
  else if(event.key === 'End') index = tabs.length - 1;
  else index = (index + (event.key === next ? 1 : -1) + tabs.length) % tabs.length;
  tabs[index].click();
  tabs[index].focus();
}

function learningDate(timestamp){
  return new Date(timestamp * 1000).toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short'});
}

function learningRows(rows){
  return {
    rows, query: '', filter: 'all', page: 0, size: 6,
    counts: {all: rows.length, boost: rows.filter(row => row.direction === 'boost').length,
             reduction: rows.filter(row => row.direction === 'reduction').length,
             chosen: rows.filter(row => row.direction === 'chosen').length,
             unchosen: rows.filter(row => row.direction === 'unchosen').length},
    get filtered(){
      var term = this.query.trim().toLocaleLowerCase();
      return this.rows.filter(row => (this.filter === 'all' || row.direction === this.filter) &&
        row.name.toLocaleLowerCase().includes(term));
    },
    get pages(){ return Math.max(1, Math.ceil(this.filtered.length / this.size)); },
    get visible(){ return this.filtered.slice(this.page * this.size, (this.page + 1) * this.size); },
    get range(){
      var count = this.filtered.length;
      return count ? (this.page * this.size + 1) + '–' + Math.min(count, (this.page + 1) * this.size) + ' of ' + count : '0 results';
    },
    selectFirst(){},
    search(){
      this.page = 0;
      this.selectFirst();
    },
    setFilter(direction){
      this.filter = direction;
      this.search();
    },
    move(delta){
      this.page = Math.max(0, Math.min(this.pages - 1, this.page + delta));
      this.selectFirst();
    }
  };
}

function learningCard(rows, kind = 'progress', weightRange = null){
  rows = rows.map(row => {
    if(kind === 'choices') return {...row, facet: row.mode_id, name: row.label,
      direction: row.picked ? 'chosen' : 'unchosen'};
    if(kind === 'sources') return {...row, facet: row.name, name: row.label,
      direction: row.weight > 1.005 ? 'boost' : row.weight < .995 ? 'reduction' : 'neutral'};
    if(kind === 'changes') return {...row, facet: row.id};
    return row;
  });
  var browser = learningRows(rows);
  Object.defineProperties(browser, {
    current: {get(){ return this.rows.find(row => row.facet === this.selected) || this.visible[0] || null; }},
    emptyTitle: {get(){
      if(this.query.trim()) return 'No matches';
      if(kind === 'choices') return this.filter === 'chosen' ? 'No groups chosen yet' : this.filter === 'unchosen' ? 'No unchosen groups' : 'No mix choices yet';
      if(kind === 'sources') return this.filter === 'boost' ? 'No categories boosted' : this.filter === 'reduction' ? 'No categories reduced' : 'No categories yet';
      if(kind === 'changes') return this.filter === 'boost' ? 'No recorded boosts' : this.filter === 'reduction' ? 'No recorded reductions' : 'No saved changes yet';
      return this.filter === 'boost' ? 'No activity toward more' : this.filter === 'reduction' ? 'No activity toward less' : 'No listening or choices yet';
    }}
  });
  browser.selected = null;
  browser.selectFirst = function(){ this.selected = null; };
  function multiplier(value){ return '×' + value.toFixed(2); }
  function votes(row){ return Number(Math.abs(row.score).toFixed(2)); }
  var totalPicks = rows.reduce((total, row) => total + (row.picked || 0), 0);
  browser.dialAvailable = function(row){ return kind !== 'progress' || row.support_percent != null; };
  browser.dialFraction = function(row){
    if(kind === 'progress') return row.support_percent / 100;
    // A pick may have no matching recorded offer, so picked/offered is not a valid scale.
    if(kind === 'choices') return totalPicks ? row.picked / totalPicks : 0;
    var value = kind === 'sources' ? row.weight : row.new_weight;
    return Math.max(0, Math.min(1, (value - weightRange.min) / (weightRange.max - weightRange.min)));
  };
  browser.dialValue = function(row){
    if(kind === 'progress') return Math.round(row.support_percent) + '%';
    if(kind === 'choices') return row.picked;
    return multiplier(kind === 'sources' ? row.weight : row.new_weight);
  };
  browser.dialLabel = function(row){
    if(kind === 'progress') return votes(row) + ' of ' + row.support_capacity + ' daily votes';
    if(kind === 'choices') return 'mix selections';
    return kind === 'sources' ? 'current source weight' : 'weight saved then';
  };
  browser.dialDetail = function(row){
    if(kind === 'progress'){
      var dayWord = count => count === 1 ? 'day' : 'days';
      return row.days + ' activity ' + dayWord(row.days) + ' · ' + row.deliberate_days + ' ' +
        dayWord(row.deliberate_days) + ' with a like or confirmed/repeated choice';
    }
    if(kind === 'choices') return row.picked + ' selected · ' + row.offered + ' offered · ' + totalPicks + ' selections overall';
    return 'Neutral ' + multiplier(1) + ' · range ' + multiplier(weightRange.min) + ' to ' + multiplier(weightRange.max);
  };
  browser.selectedReading = function(row){
    if(kind === 'progress' && row.last_day) return 'Last activity ' + row.last_day;
    if(kind === 'changes') return row.direction === 'boost' ? 'Boost step' : row.direction === 'reduction' ? 'Reduction step' : 'Saved step';
    if(kind === 'sources') return row.direction === 'boost' ? 'More from this category' : row.direction === 'reduction' ? 'Less from this category' : 'Neutral balance';
    return this.reading(row);
  };
  browser.reading = function(row){
    if(kind === 'choices') return row.picked + ' selected';
    if(kind === 'sources') return multiplier(row.weight);
    if(kind === 'changes') return multiplier(row.new_weight);
    if(row.weight == null) return 'Earlier listening and choices';
    return votes(row) + ' retained votes · ' +
      (row.direction === 'boost' ? 'More' : row.direction === 'reduction' ? 'Less' : 'Balanced');
  };
  browser.reason = function(row){
    if(kind === 'choices') return row.picked + ' selected · ' + row.offered + ' offered';
    if(kind === 'sources'){
      if(row.session) return 'Adjusted for this session.';
      if(!row.has_record) return 'Default recommendation setting.';
      return 'Saved at ' + multiplier(row.saved_weight) + '. Returns toward the default over time.';
    }
    if(kind === 'changes'){
      var effect = row.direction === 'boost' ? 'Boost' : row.direction === 'reduction' ? 'Reduction' : 'Unchanged';
      var support = row.dated ? ' Evidence score: ' + Number(row.support.toFixed(3)) + '.' : '';
      return row.source + '. ' + effect + ' of ' + multiplier(row.factor) + ' at the time of this change.' + support;
    }
    return row.reason;
  };
  browser.dateValue = function(row){
    return row.last_day || (row.updated_at == null ? null : new Date(row.updated_at * 1000).toISOString());
  };
  browser.updatedDate = function(row){
    if(row.last_day) return 'Last activity ' + row.last_day;
    if(row.updated_at == null) return kind === 'sources' && !row.has_record ? 'No adjustment recorded' : '';
    var axis = ({artist: 'Artist', genre: 'Genre', era: 'Era'})[row.axis];
    return (kind === 'changes' && axis ? axis + ' · ' : '') + learningDate(row.updated_at);
  };
  browser.facetEvidence = function(details, facet, through){
    var result = details.querySelector('.learning-facet-result');
    if(!details.open || result.dataset.state) return;
    result.dataset.state = 'loading';
    result.textContent = 'Loading listening and choices…';
    var query = new URLSearchParams({facet, through});
    htmx.ajax('GET', '/taste/learning/evidence?' + query, {target: result, swap: 'innerHTML'})
      .then(() => { result.dataset.state = 'loaded'; })
      .catch(() => { delete result.dataset.state; result.textContent = 'Close and reopen to try again.'; });
  };
  return browser;
}

function updateOut(s){
  var o = document.getElementById('out-' + s.id);
  s.style.setProperty('--knob-position', 100 * (+s.value - +s.min) / (+s.max - +s.min) + '%');
  if(s.dataset.percentage){
    var text = +(100 * (+s.value - +s.min) / (+s.max - +s.min)).toFixed(2) + '%';
    if(o) o.textContent = text;
    s.setAttribute('aria-valuetext', text);
    return;
  }
  if(o) o.textContent = (s.dataset.prefix || '') + (s.dataset.int ? Math.round(s.value) : (+s.value).toFixed(s.dataset.precision || 2));
}

function resetKnob(btn){
  var s = document.getElementById(btn.dataset.target);
  if(s){ s.value = btn.dataset.default; updateOut(s); }
}

if (!window.__tcTasteListenersBound) {
  window.__tcTasteListenersBound = true;
  document.body.addEventListener('htmx:afterRequest', function(event){
    var path = event.detail.requestConfig && event.detail.requestConfig.path;
    if(!['/taste/param', '/taste/weight', '/taste/genre-preference', '/taste/reset-param'].includes(path)) return;
    var learning = event.detail.elt && event.detail.elt.closest('#taste-settings-learning-panel');
    if(event.detail.successful && learning && document.getElementById('taste-learning-readings'))
      htmx.ajax('GET', '/taste/panels/learning', {target: '#taste-learning-readings', select: '#taste-learning-readings', swap: 'outerHTML'});
    var mix = event.detail.elt && event.detail.elt.closest('#taste-settings-mix-panel');
    var status = document.getElementById(mix ? 'taste-mix-save-status' : learning ? 'taste-learning-save-status' : 'taste-save-status');
    if(status) status.textContent = event.detail.successful
      ? (mix ? 'Change saved. This source weight will be used when the candidate pool next refreshes.' : learning ? 'Change saved.' : 'Change saved. Check your picks in Experiment.')
      : 'This change could not be saved. Reload the page to see your saved settings, then try again.';
  });
  // A knob change marks the sample stale (no auto-recompute); refreshing it clears the state.
  document.body.addEventListener('taste-stale', function(){
    var p = document.getElementById('foryou-sample'); if(p) p.classList.add('stale');
    var note = p && p.querySelector('.sample-note');
    if(note) note.textContent = 'Settings changed. Refresh the sample to see their effect.';
  });
  document.body.addEventListener('htmx:afterSwap', function(e){
    if(e.target && e.target.id === 'sample-body'){
      var p = document.getElementById('foryou-sample'); if(p) p.classList.remove('stale');
      var note = p && p.querySelector('.sample-note');
      if(note) note.textContent = 'Sample updated with your saved settings.';
    }
  });
}

function markWeightSaved(control){
  var knob = control.closest('.knob');
  var slider = knob && knob.querySelector('input[type="range"]');
  var origin = knob && knob.querySelector('.knob-origin');
  if(slider && origin) origin.textContent = 'Saved ×' + (+slider.value).toFixed(2) + ' · just now';
}
