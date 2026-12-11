/* One revision per edit. Provider and operator credentials stay in this form. */
import {button, ollamaModelKey} from './ui/common.js';

export function mountConfiguration({panel, root, node, api}) {
  const path = root + '/configuration';
  const form = node('form', undefined, {'data-ui': 'fleet-editor'});
  const groups = ['small', 'smart'];
  const states = [['unused', 'Not used'], ['small', 'small'], ['smart', 'smart']];
  const feedback = node('output', undefined, {role: 'status', 'aria-live': 'polite'});
  const operator = input('password', 'SUSI API key', {autocomplete: 'off'});
  const assignments = node('div', undefined, {class: 'chat-assignments', role: 'region',
    'aria-label': 'Models by API endpoint', tabindex: '0'});
  const refreshModels = button('Refresh models', () => discover());
  const endpointForm = node('form', undefined, {'data-ui': 'fleet-editor', id: 'chat-endpoint-form'});
  const endpointFeedback = node('output', undefined, {role: 'status', 'aria-live': 'polite'});
  let editingUrl = null;
  let inventory = new Map();
  let rankings, tableRanks = [];
  let current, providers, routes, editor;
  let writes = Promise.resolve(), modelSaveQueued = false, unsaved = false;
  let discoveryVersion = 0, discoveryTimer;

  function input(type, label, attrs = {}) {
    const wrapper = node('label', label), field = node('input', undefined, {type, ...attrs});
    wrapper.append(field);
    return {wrapper, field};
  }
  function choice(label, choices, selected) {
    const wrapper = node('label', label), field = node('select');
    for (const [value, text] of choices) field.append(node('option', text, {value}));
    field.value = selected;
    wrapper.append(field);
    return {wrapper, field};
  }
  function message(text, error = false, output = feedback) {
    output.textContent = text;
    output.dataset.state = error ? 'error' : 'success';
  }
  function endpointFields(entry = {}) {
    const provider = choice('Provider', [['ollama', 'Ollama'], ['openai', 'OpenAI-compatible']],
      entry.provider || 'ollama');
    const url = input('text', 'API base URL', {required: '', placeholder: 'http://inference-server:8000/v1', maxlength: '2048'});
    function setProviderDefault() {
      url.field.defaultValue = provider.field.value === 'ollama'
        ? 'http://localhost:11434' : '';
    }
    setProviderDefault();
    if (entry.url) url.field.value = entry.url;
    const key = input('password', entry.key_configured ? 'Replace provider API key' : 'Provider API key (optional)',
      {autocomplete: 'new-password', maxlength: '4096'});
    const clear = input('checkbox', 'Clear stored provider key');
    const fields = [provider.wrapper, url.wrapper, key.wrapper];
    if (entry.key_configured) fields.push(clear.wrapper);
    provider.field.addEventListener('change', setProviderDefault);
    return {entry, fields, url: url.field, provider: provider.field, read() {
      let value = url.field.value.trim();
      if (value && provider.field.value === 'ollama' && !/^https?:\/\//i.test(value)) value = 'http://' + value;
      const result = {url: value, provider: provider.field.value};
      if (clear.field.checked) result.api_key = '';
      else if (key.field.value) result.api_key = key.field.value;
      return result;
    }};
  }
  function configuredProvider(entry) {
    return {entry, read() {
      const {url, provider} = this.entry;
      return {url, provider};
    }};
  }
  function editEndpoint(entry) {
    editingUrl = entry?.url ?? null;
    const row = endpointFields(entry);
    const box = node('fieldset');
    const actions = node('div', undefined, {class: 'endpoint-actions'});
    actions.append(node('button', editingUrl ? 'Update endpoint' : 'Add endpoint', {type: 'submit'}));
    if (editingUrl) actions.append(button('Cancel', () => editEndpoint()));
    box.append(node('legend', editingUrl ? 'Edit API endpoint' : 'New API endpoint'), ...row.fields, actions);
    endpointForm.replaceChildren(box);
    endpointForm.onsubmit = event => {
      event.preventDefault();
      changeEndpoint(editingUrl, row.read());
    };
    if (editingUrl) row.url.focus();
  }

  // Every configuration writer starts with the revision acknowledged by the preceding writer.
  function enqueue(work) {
    writes = writes.then(work, work);
    return writes;
  }
  async function changeEndpoint(oldUrl, replacement) {
    if (endpointForm.inert) return;
    endpointForm.inert = form.inert = true;
    try {
      await enqueue(() => applyEndpoint(oldUrl, replacement));
    } catch (error) {
      saveError(error, endpointFeedback);
    } finally {
      endpointForm.inert = form.inert = false;
    }
  }
  async function applyEndpoint(oldUrl, replacement) {
    const index = current.endpoints.findIndex(entry => entry.url === oldUrl);
    const endpoints = current.endpoints.map(({url, provider}) => ({url, provider}));
    if (oldUrl === null) endpoints.push(replacement);
    else if (replacement) endpoints[index] = replacement;
    else endpoints.splice(index, 1);
    const payload = {revision: current.revision, endpoints};
    payload.rankings = current.rankings;
    for (const group of groups) {
      payload[group] = current[group].map(route => {
        if (!route.endpoints?.includes(oldUrl)) return route;
        const allowed = replacement ? route.endpoints.map(url => url === oldUrl ? replacement.url : url)
                                    : route.endpoints.filter(url => url !== oldUrl);
        return {...route, endpoints: allowed};
      });
    }
    const saved = await save(payload);
    current = saved;
    if (oldUrl === null) providers.push(configuredProvider(saved.endpoints.at(-1)));
    else if (replacement) providers[index].entry = saved.endpoints[index];
    else {
      const [removed] = providers.splice(index, 1);
      for (const route of routes) route.targets?.delete(removed);
    }
    if (replacement || editingUrl === oldUrl) editEndpoint();
    inventory.delete(oldUrl);
    editor?.updateTargets();
    discover(oldUrl === null ? saved.endpoints.at(-1).url : null);
    message(oldUrl === null ? 'Endpoint added.' : replacement ? 'Endpoint updated.' : 'Endpoint removed.', false, endpointFeedback);
  }
  function applies(route, target) {
    return route.targets === null || route.targets.has(target);
  }

  function openRoute(route = null, origin = null) {
    editor?.flushText();
    const box = node('fieldset', undefined, {class: 'chat-route-editor'});
    const legend = node('legend', route ? 'Edit model route' : 'New model route');
    const name = input('text', 'Provider model ID', {required: '', maxlength: '256', placeholder: 'Model ID from the provider'});
    name.field.value = route?.name ?? '';
    const group = choice('Chat assignment', states.slice(1), route?.group || 'small');
    const scope = choice('Eligible endpoints', [['all', 'All matching endpoints'], ['selected', 'Choose endpoints']],
      route?.targets ? 'selected' : 'all');
    const targets = node('div', undefined, {class: 'fleet-targets'});
    const error = node('span', undefined, {role: 'status', class: 'route-error'});
    const actions = node('div', undefined, {class: 'endpoint-actions'});
    const remove = button('Remove route', () => {
      routes.splice(routes.indexOf(route), 1);
      close();
      autosave();
    });
    remove.hidden = !route;
    const checked = new Map();
    function updateTargets() {
      targets.hidden = scope.field.value === 'all';
      for (const p of checked.keys()) if (!providers.includes(p)) checked.delete(p);
      targets.replaceChildren();
      for (const p of providers) {
        const item = input('checkbox', p.entry.url);
        item.field.checked = checked.get(p)?.checked ?? (route ? applies(route, p) : false);
        checked.set(p, item.field);
        targets.append(item.wrapper);
      }
      if (!providers.length) targets.append(node('small', 'No endpoints configured.'));
    }
    updateTargets();
    let timer;
    const active = {route, origin, box, updateTargets, flushText() { if (timer) commit(); }};
    editor = active;
    function commit() {
      clearTimeout(timer);
      timer = null;
      if (editor !== active) return;
      const id = name.field.value.trim(), alias = group.field.value;
      const selected = scope.field.value === 'all' ? null : new Set(providers.filter(p => checked.get(p).checked));
      const sameTargets = selected === null ? route?.targets === null : route?.targets?.size === selected.size &&
        [...selected].every(p => route.targets.has(p));
      let problem = '';
      if (!id || /[\s\x00-\x1f\x7f]/.test(id)) problem = 'Enter a model ID without spaces.';
      else if (routes.some(r => r !== route && r.group === alias && r.name.toLowerCase() === id.toLowerCase())) {
        problem = 'This route already exists. Edit its eligible endpoints in the table.';
      } else if (route?.name !== id || route.group !== alias || !sameTargets) {
        const hasOllama = endpoints => [...(endpoints ?? providers)].some(p => p.entry.provider === 'ollama');
        const conflict = routes.some(r => r !== route && r.group !== alias && (r.targets === null || r.targets.size) &&
          (r.name.toLowerCase() === id.toLowerCase() || (ollamaModelKey(r.name) === ollamaModelKey(id) &&
          (hasOllama(selected) || hasOllama(r.targets)))));
        if (conflict && (selected === null || selected.size)) problem = 'Clear the other assignment for this model first.';
      }
      error.textContent = problem;
      name.field.setAttribute('aria-invalid', String(Boolean(problem)));
      if (problem || (route?.name === id && route.group === alias && sameTargets)) return;
      if (!route) {
        route = {};
        routes.push(route);
        active.route = route;
        remove.hidden = false;
        legend.textContent = 'Edit model route';
      } else if (rankings.has(route.name.toLowerCase()) && !rankings.has(id.toLowerCase())) {
        rankings.set(id.toLowerCase(), rankings.get(route.name.toLowerCase()));
      }
      Object.assign(route, {name: id, group: alias, targets: selected, fromInventory: false});
      routesChanged();
    }
    function close() {
      clearTimeout(timer);
      editor = null;
      drawAssignments();
      const triggers = [...assignments.querySelectorAll('.route-edit')].filter(b => b.route === route);
      const original = triggers.find(b => b.closest('tbody').dataset.endpoint === origin?.entry?.url);
      (original || triggers[0] || assignments.querySelector('.route-add')).focus({preventScroll: true});
    }
    function scheduleText() {
      clearTimeout(timer);
      timer = setTimeout(commit, 300);
    }
    name.field.addEventListener('input', scheduleText);
    name.field.addEventListener('change', scheduleText);
    name.field.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); commit(); }
    });
    scope.field.addEventListener('change', () => { targets.hidden = scope.field.value === 'all'; });
    box.addEventListener('change', e => { if (e.target.type !== 'text' && name.field.value.trim()) commit(); });
    actions.append(button('Close', () => { if (name.field.value.trim()) commit(); close(); }), remove);
    box.append(legend, name.wrapper, group.wrapper, scope.wrapper, targets, error, actions);
    drawAssignments();
    name.field.focus();
  }

  function assign(target, key, name, group) {
    editor?.flushText();
    let destination;
    for (const route of [...routes]) {
      if (key(route.name) !== key(name)) continue;
      if (route.group === group) {
        if (!destination || applies(route, target)) destination = route;
      } else if (applies(route, target)) {
        if (route.targets === null) route.targets = new Set(providers);
        route.targets.delete(target);
        if (route.fromInventory && !route.targets.size) routes.splice(routes.indexOf(route), 1);
      }
    }
    if (group !== states[0][0]) {
      if (!destination) {
        destination = {name, group, targets: new Set(), fromInventory: true};
        routes.push(destination);
      }
      destination.targets?.add(target);
    }
    editor = null;
    routesChanged();
  }

  function updateGroupChoices(rows) {
    for (const row of rows) {
      // Only Ollama treats an omitted tag as :latest. Other providers can advertise both IDs.
      const others = rows.filter(other => other.url !== row.url &&
        (other.name === row.name || other.provider === 'ollama' || row.provider === 'ollama'));
      for (const radio of row.choices.querySelectorAll('input[value=small], input[value=smart]')) {
        const opposite = radio.value === 'small' ? 'smart' : 'small';
        const source = others.find(other => other.groups.has(opposite));
        radio.disabled = Boolean(source);
        radio.parentElement.title = source ? 'Assigned to ' + opposite + ' at ' + source.url : '';
      }
    }
  }

  function bindChatRankings(editingField) {
    // An Ollama inventory can advertise a :latest tag for a route configured without it.
    const ollamaNames = new Set(tableRanks.filter(row => row.provider === 'ollama').map(row => ollamaModelKey(row.name)));
    for (const tagged of ollamaNames) {
      if (!tagged.endsWith(':latest')) continue;
      const bare = tagged.slice(0, -7);
      if (rankings.has(bare) && rankings.has(tagged) && rankings.get(bare) !== rankings.get(tagged)) {
        ollamaNames.delete(tagged);
      }
    }

    const groups = new Map();
    for (const {name, field} of tableRanks) {
      const literal = name.toLowerCase(), tagged = ollamaModelKey(name);
      const key = ollamaNames.has(tagged) ? tagged : literal;
      if (!groups.has(key)) groups.set(key, {names: new Set(), inputs: []});
      const group = groups.get(key);
      group.names.add(literal);
      group.inputs.push(field);
    }
    for (const route of routes) {
      const literal = route.name.toLowerCase(), tagged = ollamaModelKey(route.name);
      groups.get(ollamaNames.has(tagged) ? tagged : literal)?.names.add(literal);
    }
    for (const [key, {names, inputs}] of groups) {
      if (ollamaNames.has(key) && key.endsWith(':latest')) {
        for (const alias of [key, key.slice(0, -7)]) if (rankings.has(alias)) names.add(alias);
      }
      const savedName = rankings.has(key) ? key : [...names].find(name => rankings.has(name));
      const saved = rankings.get(savedName);
      if (saved !== undefined) for (const name of names) rankings.set(name, saved);
      for (const field of inputs) {
        if (field !== editingField) field.value = saved ?? '';
        field.oninput = () => {
          if (field.validity.badInput) return;
          for (const name of names) {
            if (field.value === '') rankings.delete(name);
            else rankings.set(name, field.valueAsNumber);
          }
          for (const other of inputs) if (other !== field) other.value = field.value;
          autosave();
        };
      }
    }
  }

  function drawAssignments() {
    if (!form.contains(assignments)) return;
    tableRanks = [];
    const table = node('table', undefined, {'aria-label': 'Chat model assignments'});
    const add = button('Add model route', () => openRoute());
    add.className = 'route-add';
    table.createCaption().append(add);
    const header = table.createTHead().insertRow();
    header.append(node('th', 'API endpoint', {scope: 'col'}), node('th', 'Provider model', {scope: 'col'}));
    header.append(node('th', 'Chat assignment', {scope: 'col', class: 'assignment-column'}),
      node('th', 'Ranking', {scope: 'col', class: 'ranking-column'}));
    const focused = document.activeElement;
    const focusedGroup = focused?.closest('[role=radiogroup]')?.ariaLabel;
    let refocus = focused?.classList.contains('route-add') ? add : null;
    let editorAnchor;
    function routeActions(cell, row, matches, origin) {
      for (const route of matches) {
        const title = route.group + ' · ' + route.name;
        const edit = button(matches.length > 1 ? 'Edit ' + title : 'Edit route',
          () => openRoute(route, origin));
        edit.className = 'route-edit';
        edit.route = route;
        edit.title = 'Edit ' + route.group + ' route for ' + route.name;
        edit.setAttribute('aria-label', edit.title);
        if (editor?.origin != null && editor.route === route && (!editorAnchor || editor.origin === origin)) editorAnchor = row;
        if (focused?.route === route && focused.closest('tbody')?.dataset.endpoint === row.parentNode.dataset.endpoint) refocus = edit;
        cell.append(edit);
      }
    }
    function rankingCell(name, provider, location) {
      const rank = input('number', '', {step: 'any', 'aria-label': 'Ranking for ' + name + ' at ' + location});
      if (focused?.type === 'number' && focused.ariaLabel === rank.field.ariaLabel) {
        rank.field.replaceWith(focused);
        rank.field = refocus = focused;
      }
      rank.wrapper.className = 'chat-ranking';
      rank.wrapper.prepend(node('span', 'Ranking'));
      tableRanks.push({name, provider, field: rank.field});
      const cell = node('td');
      cell.append(rank.wrapper);
      return cell;
    }
    const rowsByModel = new Map();
    let radioId = 0;
    for (const target of providers) {
      const {url, provider} = target.read();
      const advertised = inventory.get(url);
      const key = provider === 'ollama' ? ollamaModelKey : name => name.toLowerCase();
      const names = new Map();
      for (const name of advertised || []) {
        if (!names.has(key(name))) names.set(key(name), {name, available: true, matches: []});
      }
      for (const route of routes) {
        if (!applies(route, target)) continue;
        const id = key(route.name);
        if (!names.has(id)) names.set(id, {name: route.name, available: false, matches: []});
        names.get(id).matches.push(route);
      }
      const body = table.createTBody();
      body.dataset.endpoint = url;
      const endpoint = node('th', undefined, {scope: 'rowgroup', rowspan: Math.max(1, names.size)});
      const identity = node('div', undefined, {class: 'endpoint-identity'});
      const address = provider === 'ollama' ? url.replace(/\/v1$/, '') : url;
      const edit = button(address, () => editEndpoint(target.entry));
      edit.className = 'endpoint-address';
      edit.dataset.url = url;
      edit.title = 'Edit endpoint ' + url;
      edit.setAttribute('aria-label', edit.title);
      const remove = document.getElementById('remove-chat-endpoint').content.firstElementChild.cloneNode(true);
      remove.title = 'Remove endpoint ' + url;
      remove.setAttribute('aria-label', remove.title);
      remove.addEventListener('click', () => changeEndpoint(url, null));
      if (focused?.title === edit.title) refocus = edit;
      if (focused?.title === remove.title) refocus = remove;
      identity.append(edit, remove);
      endpoint.append(identity, node('small', provider === 'ollama' ? 'Ollama' : 'OpenAI-compatible'));
      let notice = '';
      if (!Array.isArray(advertised)) notice = refreshModels.disabled ? 'Checking inventory…' : 'Inventory unavailable.';
      else if (!advertised.length) notice = 'No models advertised.';
      if (names.size && notice) endpoint.append(node('small', notice));
      for (const {name, available, matches} of [...names.values()].sort((a, b) => a.name.localeCompare(b.name))) {
        const tr = body.insertRow();
        if (body.rows.length === 1) tr.append(endpoint);
        const model = node('th', name, {scope: 'row'});
        if (Array.isArray(advertised) && !available) model.append(node('small', 'Not currently advertised'));
        routeActions(model, tr, matches, target);
        const groups = new Set(matches.map(route => route.group));
        const choices = node('div', undefined, {class: 'chat-choices', role: 'radiogroup', 'aria-label': name + ' at ' + url});
        const modelKey = ollamaModelKey(name);
        if (!rowsByModel.has(modelKey)) rowsByModel.set(modelKey, []);
        rowsByModel.get(modelKey).push({name: name.toLowerCase(), url, provider, groups, choices});
        const conflict = groups.size > 1 ? node('small', 'Currently assigned to both groups. Choose one to replace them.') : null;
        const radioName = 'assignment-' + ++radioId;
        for (const [value, label] of states) {
          const radio = node('input', undefined, {type: 'radio', name: radioName, value});
          if (focusedGroup === choices.ariaLabel && focused.value === value) refocus = radio;
          radio.checked = groups.size === 0 ? value === states[0][0] : groups.size === 1 && groups.has(value);
          radio.addEventListener('change', () => assign(target, key, name, value));
          const wrapper = node('label');
          wrapper.append(radio, label);
          choices.append(wrapper);
        }
        tr.append(model);
        const cell = node('td', undefined, {class: 'chat-assignment-cell'});
        cell.append(choices);
        if (conflict) cell.append(conflict);
        tr.append(cell, rankingCell(name, provider, url));
      }
      if (!names.size) {
        const tr = body.insertRow();
        tr.append(endpoint, node('td', notice, {colspan: 3}));
      }
    }
    // Disabled routes and wildcard routes in an empty fleet have no provider row to host their controls.
    for (const route of routes.filter(r => r.targets ? !r.targets.size : !providers.length)) {
      const row = table.createTBody().insertRow();
      row.className = 'route-without-endpoint';
      const location = route.targets ? 'No endpoints selected' : 'All matching endpoints';
      row.insertCell().textContent = location;
      const model = node('th', route.name, {scope: 'row'});
      row.append(model);
      routeActions(model, row, [route], location);
      const assignment = node('td', route.group);
      row.append(assignment, rankingCell(route.name, '', location + ' (' + route.group + ')'));
    }
    if (!providers.length && !routes.length) {
      const cell = table.createTBody().insertRow().insertCell();
      cell.colSpan = 4;
      cell.textContent = 'Add an endpoint above to discover models, or enter a model route here.';
    }
    if (editor) {
      const editingField = editor.box.contains(focused) ? focused : null;
      let row;
      if (editorAnchor) row = editorAnchor.parentNode.insertRow(editorAnchor.sectionRowIndex + 1);
      else {
        const body = table.createTBody();
        table.insertBefore(body, table.tBodies[0]);
        row = body.insertRow();
      }
      const endpoint = editorAnchor?.parentNode.rows[0].cells[0];
      const cell = row.insertCell();
      cell.colSpan = endpoint?.scope === 'rowgroup' ? 3 : 4;
      if (cell.colSpan === 3) endpoint.rowSpan++;
      cell.append(editor.box);
      if (editingField) refocus = editingField;
    }
    for (const peers of rowsByModel.values()) updateGroupChoices(peers);
    bindChatRankings(refocus);
    assignments.replaceChildren(table);
    refocus?.focus({preventScroll: true});
  }

  async function discover(addedUrl, background = false) {
    clearTimeout(discoveryTimer);
    const version = ++discoveryVersion;
    refreshModels.disabled = true;
    if (!background) drawAssignments();
    if (!providers.length) return;
    let next;
    try {
      const fleet = await api('/monitoring/endpoints');
      next = new Map(fleet.endpoints.map(e => [e.url, e.inventory]));
    } catch {
      next = new Map();
    }
    if (version !== discoveryVersion) return;
    refreshModels.disabled = false;
    const changed = providers.some(p => {
      const url = p.entry.url;
      return JSON.stringify(inventory.get(url)) !== JSON.stringify(next.get(url));
    });
    inventory = next;
    if (!background || changed) drawAssignments();
    if (addedUrl && assignments.scrollHeight > assignments.clientHeight) {
      const buttons = assignments.querySelectorAll('.endpoint-address');
      const added = Array.from(buttons).find(button => button.dataset.url === addedUrl);
      if (added) {
        const top = added.closest('tbody').getBoundingClientRect().top;
        const header = assignments.querySelector('thead').getBoundingClientRect().height;
        assignments.scrollTop += top - assignments.getBoundingClientRect().top - header;
      }
    }
    if (!document.hidden) discoveryTimer = setTimeout(() => discover(null, true), 15000);
  }

  window.addEventListener('beforeunload', event => {
    editor?.flushText();
    if (unsaved) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
  document.addEventListener('visibilitychange', () => {
    clearTimeout(discoveryTimer);
    if (!document.hidden && providers?.length && !refreshModels.disabled) discover(null, true);
  });
  function routesChanged() {
    drawAssignments();
    autosave();
  }
  function render(snapshot) {
    current = snapshot;
    rankings = new Map(Object.entries(snapshot.rankings || {}));
    editor = null;
    providers = current.endpoints.map(configuredProvider);
    routes = groups.flatMap(group => current[group].map(({name, endpoints}) => ({
      name, group,
      targets: endpoints == null ? null : new Set(providers.filter(p => endpoints.includes(p.entry.url))),
    })));
    const toolbar = node('div', undefined, {class: 'chat-assignment-heading'});
    const actions = node('div', undefined, {class: 'endpoint-actions'});
    actions.append(node('a', 'Monitor endpoints', {href: 'models.html'}), refreshModels);
    toolbar.append(node('h2', 'Model assignments'), actions);
    const hint = 'Changes save automatically. Use Edit route to change the model ID, group, or eligible endpoints for the whole route.';
    form.replaceChildren(toolbar, node('p', hint), feedback, assignments);
    operator.wrapper.hidden = !current.requires_key;
    if (!endpointForm.firstElementChild || (editingUrl && !current.endpoints.some(e => e.url === editingUrl))) editEndpoint();
    panel.replaceChildren(operator.wrapper, endpointForm, endpointFeedback, form);
    inventory.clear();
    discover();
  }
  async function load() {
    endpointForm.inert = form.inert = true;
    try {
      const response = await fetch(path, {cache: 'no-store'});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      render(await response.json());
      unsaved = false;
      message('');
      message('', false, endpointFeedback);
    } catch (error) {
      message('Could not load configuration. ' + error.message, true);
      panel.replaceChildren(feedback, button('Retry', load));
    } finally {
      endpointForm.inert = form.inert = false;
    }
  }
  function changes() {
    const result = {revision: current.revision, endpoints: providers.map(p => p.read())};
    for (const key of groups) result[key] = [];
    result.rankings = Object.fromEntries(rankings);
    for (const route of routes) {
      const model = {name: route.name};
      if (route.targets !== null) model.endpoints = Array.from(route.targets, target => target.entry.url);
      result[route.group].push(model);
    }
    return result;
  }
  async function save(payload) {
    const headers = {'Content-Type': 'application/json'};
    if (operator.field.value) headers.Authorization = 'Bearer ' + operator.field.value;
    const body = JSON.stringify(payload);
    const response = await fetch(path, {method: 'PUT', headers, body, keepalive: new Blob([body]).size <= 65536});
    const value = await response.json();
    if (!response.ok) {
      const error = new Error(typeof value.detail === 'string' ? value.detail : 'Save failed (HTTP ' + response.status + ').');
      error.code = value.code;
      throw error;
    }
    return value;
  }
  function saveError(error, output, retry) {
    message(error.message || 'Could not confirm the save.', true, output);
    if (error.code === 'revision_conflict') output.append(' ', button('Reload saved configuration', () => enqueue(load)));
    else if (retry) output.append(' ', button('Retry', retry));
  }
  function autosave() {
    unsaved = true;
    if (modelSaveQueued) return;
    modelSaveQueued = true;
    enqueue(async () => {
      modelSaveQueued = false;
      if (!unsaved) return;
      if (current.requires_key && !operator.field.value) {
        message('Enter your SUSI API key to save these edits.', true);
        return;
      }
      unsaved = false;
      message('Saving…');
      try {
        current = await save(changes());
        if (!unsaved) message('Changes saved.');
      } catch (error) {
        unsaved = true;
        saveError(error, feedback, autosave);
      }
    });
  }
  operator.field.addEventListener('change', () => { if (unsaved) autosave(); });
  operator.field.addEventListener('keydown', event => {
    if (event.key === 'Enter' && unsaved) autosave();
  });
  form.addEventListener('submit', event => event.preventDefault());
  load();
}
