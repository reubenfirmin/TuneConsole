/* Search, filters, detail panels and navigation for the read-only SQLite diagram. */
import {layoutSchema} from './schema-admin-layout.js';
import {createSchemaDiagram} from './schema-admin-renderer.js';
import {entityDescriptions, installedFilters} from './schema-admin-filters.js';

function mountSchemaMap(root, signal) {
  const get = id => root.querySelector(`#sd-${id}`);
  const {entities, edges} = JSON.parse(get('data').textContent);
  const byId = new Map(entities.map(entity => [entity.id, entity]));
  const filters = installedFilters(byId, edges);
  const links = new Map(entities.map(entity => [entity.id, []]));
  for (const edge of edges) {
    links.get(edge.source).push(edge);
    if (edge.source !== edge.target) links.get(edge.target)?.push(edge);
  }

  const filter = get('filter'), search = get('search'), results = get('results'), detail = get('detail');
  let selected, visible;
  const count = (n, noun) => `${n} ${noun}${n === 1 ? '' : 's'}`;
  const inView = id => !visible || visible.has(id);
  const kind = entity => entity.kind === 'virtual' ? 'Virtual table' : entity.kind === 'view' ? 'View' : 'Table';
  const diagram = createSchemaDiagram(root, layoutSchema(entities, edges, filters), links, {
    count, kind, signal,
    select(id, keyboard) {
      show(id);
      if (keyboard) detail.querySelector('button').focus();
    },
  });

  function updateInventory(edgeCount) {
    const shown = entities.filter(entity => inView(entity.id));
    const views = shown.filter(entity => entity.kind === 'view').length;
    get('inventory').textContent = [count(shown.length - views, 'table'), count(views, 'view'),
      count(edgeCount, 'foreign key')].join(' · ');
  }

  function html(tag, text, className) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  function action(label, handler, className) {
    const button = html('button', label, className);
    button.type = 'button';
    button.addEventListener('click', handler);
    return button;
  }

  function renderDetails(entity) {
    detail.hidden = !entity;
    detail.replaceChildren();
    if (!entity) return;
    const top = html('div', undefined, 'sd-detail-top');
    top.append(html('p', kind(entity)),
      action('Close details', () => { show(); diagram.focusCard(entity.id); }, 'sd-close'));
    detail.append(top, html('h2', entity.id));
    const description = entityDescriptions.get(entity.id);
    if (description) detail.append(html('p', description, 'sd-entity-description'));
    const fields = html('table', undefined, 'sd-columns');
    const headers = fields.createTHead().insertRow();
    for (const title of ['Column', 'Type', 'Key']) {
      const header = html('th', title);
      header.scope = 'col';
      headers.append(header);
    }
    const body = fields.createTBody();
    for (const column of entity.columns) {
      const row = body.insertRow();
      row.insertCell().textContent = column.name;
      const type = row.insertCell();
      type.textContent = column.type || '—';
      type.title = [column.required ? 'NOT NULL' : '', column.hidden >= 2 ? 'Generated' : '',
        column.default === null ? '' : `DEFAULT ${column.default}`].filter(Boolean).join(' · ');
      row.insertCell().textContent = [column.pk ? 'PK' : '', column.fk ? 'FK' : ''].filter(Boolean).join(' / ');
    }
    detail.append(fields);
    const relations = links.get(entity.id);
    for (const [title, connections] of [
      ['References', relations.filter(edge => edge.source === entity.id)],
      ['Referenced by', relations.filter(edge => edge.target === entity.id && edge.source !== entity.id)],
    ]) {
      if (!connections.length) continue;
      detail.append(html('h3', title));
      for (const edge of connections) {
        const other = edge.source === entity.id ? edge.target : edge.source;
        const label = `${edge.source} (${edge.columns.join(', ')}) references ${edge.target} (${edge.referenced_columns.join(', ')})`;
        const row = html('div', undefined, 'sd-reference');
        if (byId.has(other) && other !== entity.id && inView(other)) {
          row.append(action(other, () => { show(other); detail.querySelector('button').focus(); }));
        }
        else row.append(html('strong', other));
        const actions = [['UPDATE', edge.on_update], ['DELETE', edge.on_delete]]
          .filter(([, value]) => value !== 'NO ACTION').map(([operation, value]) => `ON ${operation} ${value}`);
        row.append(html('small', [label, ...actions].join(' · ')));
        detail.append(row);
      }
    }
    const ddl = html('details', undefined, 'sd-definition');
    ddl.append(html('summary', 'SQL definition'), html('pre', entity.sql || ''));
    detail.append(ddl);
    detail.scrollTop = 0;
  }

  function show(id, updateUrl = true) {
    const entity = inView(id) ? byId.get(id) : undefined;
    selected = entity?.id;
    renderDetails(entity);
    root.dataset.mode = entity ? 'entity' : 'overview';
    diagram.highlight(selected);
    if (updateUrl) {
      const hash = entity ? `#entity=${encodeURIComponent(entity.id)}` : '';
      history.replaceState(history.state, '', location.pathname + location.search + hash);
    }
  }

  function applyFilter() {
    const id = filter.value;
    visible = filters.get(id) || null;
    updateInventory(diagram.filter(id, visible));
    search.value = '';
    results.hidden = true;
    show();
  }

  function choose(entity) {
    search.value = '';
    results.hidden = true;
    show(entity.id);
    detail.querySelector('button').focus();
  }

  function matches() {
    const query = search.value.trim().toLowerCase();
    if (!query) return [];
    const hits = entities.filter(entity => inView(entity.id) && entity.id.toLowerCase().includes(query));
    return hits.sort((a, b) => Number(!a.id.toLowerCase().startsWith(query)) - Number(!b.id.toLowerCase().startsWith(query)));
  }

  function offerMatches() {
    const hits = matches();
    results.hidden = !search.value.trim();
    results.replaceChildren(...hits.slice(0, 20).map(entity => {
      const option = action(entity.id, () => choose(entity));
      option.append(html('small', kind(entity)));
      return option;
    }));
    if (!hits.length && !results.hidden) results.append(html('p', 'No matching tables or views.'));
  }

  search.addEventListener('input', offerMatches);
  search.addEventListener('focus', offerMatches);
  search.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      const first = matches()[0];
      if (first) { event.preventDefault(); choose(first); }
    }
    if (event.key === 'ArrowDown' && !results.hidden) {
      event.preventDefault();
      results.querySelector('button')?.focus();
    }
  });
  root.querySelector('.sd-search').addEventListener('focusout', event => {
    if (!event.currentTarget.contains(event.relatedTarget)) results.hidden = true;
  });
  root.querySelector('.sd-search').addEventListener('keydown', event => {
    if (event.key === 'Escape') { search.focus(); results.hidden = true; }
  });
  get('fit').addEventListener('click', diagram.fit, {signal});
  get('zoom-in').addEventListener('click', () => diagram.zoom(.8), {signal});
  get('zoom-out').addEventListener('click', () => diagram.zoom(1.25), {signal});
  function fromUrl() {
    const id = new URLSearchParams(location.hash.slice(1)).get('entity');
    if (byId.has(id) ? selected !== id : selected || !diagram.framed) show(id, false);
  }
  for (const entity of entities) {
    if (!filters.has(entity.id)) continue;
    const option = html('option', entity.id);
    option.value = entity.id;
    filter.append(option);
  }
  filter.value = '';
  filter.addEventListener('change', applyFilter);
  updateInventory(edges.length);
  window.addEventListener('hashchange', fromUrl, {signal});
  fromUrl();
}

let activeRoot, events;
function unmount() {
  events?.abort();
  activeRoot = null;
}
function mount() {
  const root = document.getElementById('schema-map');
  if (!root || activeRoot === root) return;
  unmount();
  activeRoot = root;
  events = new AbortController();
  mountSchemaMap(root, events.signal);
}
window.addEventListener('app-page-leaving', unmount);
window.addEventListener('app-page-changed', mount);
mount();
