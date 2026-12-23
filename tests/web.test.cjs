const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

function dashboard(firstArg = {}, animationFrame = callback => callback()) {
  const isFn = typeof firstArg === 'function';
  const fetchRequest = isFn ? firstArg : (firstArg && firstArg.fetchRequest);
  const overrides = isFn ? {} : (firstArg || {});
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, {
    innerHTML: '', textContent: '', value: '', hidden: false, disabled: false, title: '', dataset: {}, attrs: {}, listeners: {},
    classList: { add() {}, remove() {}, toggle() {} },
    children: [],
    style: { setProperty() {}, removeProperty() {} },
    appendChild(child) {
      if (child.parentNode) child.parentNode.children = child.parentNode.children.filter(item => item !== child);
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    contains(node) { return node === this; },
    querySelectorAll() { return []; },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
    removeAttribute(name) { delete this.attrs[name]; },
    focus() {},
  }]));
  elements.get('sheet-panel').appendChild(elements.get('sheet-form'));
  const document = {
    body: elements.get('list'),
    getElementById(id) {
      assert.ok(elements.has(id), `Missing element: ${id}`);
      return elements.get(id);
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    listeners: {},
    addEventListener(type, listener) { this.listeners[type] = listener; },
  };
  Object.assign(document, overrides.document || {});
  let nowMs = 0;
  const win = { location: { hash: '' }, addEventListener() {}, history: {}, ...(overrides.window || {}) };
  const nav = overrides.navigator || win.navigator || {};
  win.navigator = nav;
  const context = vm.createContext({
    window: win, navigator: nav, location: win.location, AbortSignal,
    document, performance: { now: () => nowMs },
    fetch: (url, options) => {
      if (fetchRequest && !overrides.rawUploads && typeof url === 'string' && url.startsWith('/api/upload-bin?')) return legacyUploadRequest(url, options);
      const fleetPoll = typeof url === 'string' && (url === '/api/fleet' || url.startsWith('/api/fleet/'));
      const usagePoll = typeof url === 'string' && url.startsWith('/api/usage');
      const infoPoll = url === '/api/info';
      const quickRepliesPoll = url === '/api/quick-replies' && (!options || !options.method || options.method === 'GET');
      if (!fetchRequest || (fleetPoll && !overrides.allowFleetFetch) || (usagePoll && !overrides.allowUsageFetch)
        || (infoPoll && !overrides.allowInfoFetch) || (quickRepliesPoll && !overrides.allowQuickRepliesFetch)) {
        return new Promise(() => {});
      }
      return fetchRequest(url, options);
    },
    setInterval() {}, setTimeout() {}, clearTimeout() {}, requestAnimationFrame: animationFrame, CSS: { escape: value => String(value) },
    ...(overrides.globals || {}),
  });
  // Uploads go out as a raw body now. Most tests care about what was sent, not how it was framed, so
  // show them the equivalent legacy JSON call (with the page's own blobToBase64, which tests may stub).
  const legacyUploadRequest = async (url, options) => {
    const { filename, raw_sha256: rawSha256, ...route } = Object.fromEntries(new URL(url, 'http://test').searchParams);
    const data = await context.blobToBase64(options.body);
    return fetchRequest('/api/upload', {
      ...options, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...route, data, ...(filename ? { filename } : {}), ...(rawSha256 ? { raw_sha256: rawSha256 } : {}) }),
    });
  };
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  vm.runInContext(script, context);
  return {
    elements,
    context,
    document,
    setNow(ms) { nowMs = ms; },
    render: data => context.render(data),
    renderUsage: data => context.renderUsage(data),
    open: agent => context.openSheet(agent),
    close: () => context.closeSheet(),
    refreshPreview: () => elements.get('sheet-refresh').listeners.click(),
    visibility: state => { document.visibilityState = state; },
  };
}

function agent(host, state, tracked = true, pending = false) {
  return { host, state, tracked, pending, pane: '%1', pid: '123' };
}

function hostNames(element) {
  return [...element.innerHTML.matchAll(/data-host="([^"]*)"/g)].map(([, name]) => name);
}

test('cached usage renders every provider on startup with a saved project', () => {
  const values = {
    'tmux-attn:project-filter': 'minday',
    'tmux-attn:usage-cache': JSON.stringify({ accounts: [
      { provider: 'codex', account: 'cached', windows: [{ label: 'Weekly', usedPercent: 25 }] },
      { provider: 'claude', account: 'other', windows: [{ label: 'Weekly', usedPercent: 50 }] },
    ] }),
  };
  const ui = dashboard({ globals: { sessionStorage: {
    getItem: key => values[key] || null, setItem() {}, removeItem() {},
  } } });
  assert.match(ui.elements.get('agent-usage').innerHTML, /cached/);
  assert.match(ui.elements.get('agent-usage').innerHTML, /other/);
  assert.equal(typeof ui.elements.get('hosts').listeners.click, 'function');
});

test('Cursor Bot shows its own reset countdown beside remaining allowance', () => {
  const resetsAt = new Date(Date.now() + 12 * 3600000).toISOString();
  const values = {
    'tmux-attn:usage-cache': JSON.stringify({ accounts: [
      { provider: 'cursor', account: 'alice', windows: [
        { key: 'grokBot', label: 'Grok Bot', shortLabel: 'Bot', usedPercent: 94, resetsAt },
      ] },
    ] }),
  };
  const ui = dashboard({ globals: { sessionStorage: {
    getItem: key => values[key] || null, setItem() {}, removeItem() {},
  } } });
  const html = ui.elements.get('agent-usage').innerHTML;
  assert.match(html, /Bot<\/span>/);
  assert.match(html, /剩 6%/);
  assert.match(html, /class="usage-win-reset">12h<\/span>/);
  assert.match(html, /12h 後重置/);
});

test('host counts exclude shells and sort active hosts before empty/offline hosts', () => {
  const ui = dashboard();
  const hosts = [
    { name: 'offline', ok: false }, { name: 'idle', ok: true },
    { name: 'alpha', ok: true }, { name: 'beta', ok: true },
  ];
  ui.render({ hosts, agents: [
    agent('alpha', 'RUNNING'), agent('beta', 'WAIT'), agent('beta', 'IDLE', true, true),
    agent('idle', 'SHELL'), agent('idle', 'RUNNING', false),
  ] });
  const pills = ui.elements.get('hosts');
  assert.deepEqual(hostNames(pills), ['', 'beta', 'alpha', 'idle', 'offline']);
  assert.match(pills.innerHTML, /全部<span class="count">\(3\)/);
  assert.match(pills.innerHTML, /class="host-pill tone-\d empty"[^>]*>idle.*?\(0\)/);
  assert.match(pills.innerHTML, /class="host-pill tone-\d bad"[^>]*>offline offline/);
  assert.deepEqual(hosts.map(host => host.name), ['offline', 'idle', 'alpha', 'beta']);
});

test('host filter updates summary and cards while keeping fleet counts', () => {
  const ui = dashboard();
  const hosts = [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }];
  ui.render({ hosts, agents: [agent('alpha', 'WAIT'), agent('beta', 'RUNNING')] });
  const click = name => ui.elements.get('hosts').listeners.click({
    target: { closest: () => ({ dataset: { host: name } }) },
  });
  click('alpha');
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'wait'), 1);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'running'), 0);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /group-running/);
  assert.match(ui.elements.get('hosts').innerHTML, /全部<span class="count">\(2\)/);
  click('');
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'running'), 1);
  assert.match(ui.elements.get('list').innerHTML, /group-running/);
});

test('unnamed local agents count against the local host and stale filters clear', () => {
  const ui = dashboard();
  ui.render({ hosts: [{ name: 'old', ok: true }], agents: [agent('old', 'WAIT')] });
  ui.elements.get('hosts').listeners.click({
    target: { closest: () => ({ dataset: { host: 'old' } }) },
  });
  ui.render({ hosts: [{ name: 'local-machine', source: 'local', ok: true }],
    agents: [agent('', 'IDLE', true, true)] });
  assert.deepEqual(hostNames(ui.elements.get('hosts')), ['local-machine']);
  assert.match(ui.elements.get('hosts').innerHTML, /local-machine.*?\(1\)/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.doesNotMatch(ui.elements.get('meta').textContent, /篩選/);
});

test('host labels and attributes escape HTML', () => {
  const ui = dashboard();
  const name = '<work>"&';
  ui.render({ hosts: [{ name, ok: true }], agents: [] });
  const pills = ui.elements.get('hosts').innerHTML;
  assert.match(pills, /data-host="&lt;work&gt;&quot;&amp;"/);
  assert.doesNotMatch(pills, /<work>/);
});

function filterSession(cli, host = 'work', state = 'RUNNING', extra = {}) {
  return { ...agent(host, state), cli, project: `${host}-${cli}`, pane: `%${host}-${cli}`, ...extra };
}

function pickProject(ui, name) {
  ui.elements.get('project-filters').listeners.click({ target: {
    closest: () => ({ dataset: { projectFilter: name } }),
  } });
}

test('project chips sort by count then name and escape labels and keys, ignoring untracked and shell panes', () => {
  const ui = dashboard();
  const escaped = '<Tmux>"&';
  const cory = filterSession('codex', 'alpha', 'RUNNING', { project: ' Cory ' });
  const minday = filterSession('claude', 'beta', 'RUNNING', { project: '   ', repo: 'Minday' });
  const tmux = filterSession('custom', 'alpha', 'RUNNING', { project: escaped });
  const shell = filterSession('zsh', 'alpha', 'SHELL', { project: 'Cory' });
  ui.render({ agents: [minday, cory, tmux, shell,
    filterSession('claude', 'alpha', 'IDLE', { project: 'Minday', later: true }),
    filterSession('pi', 'alpha', 'RUNNING', { tracked: false, project: 'ignored' }),
    filterSession('codex', 'beta', 'RUNNING', { project: '', window: 'work' }),
  ] });
  const chips = ui.elements.get('project-filters');
  assert.equal(chips.hidden, false);
  assert.deepEqual([...chips.innerHTML.matchAll(/data-project-filter="([^"]*)"/g)].map(m => m[1]),
    ['', 'minday', '&lt;tmux&gt;&quot;&amp;', 'cory']);
  assert.match(chips.innerHTML, /全部<span class="count">5<\/span>/);
  assert.match(chips.innerHTML, />Cory<span class="count">1<\/span>/);
  assert.match(chips.innerHTML, />Minday<span class="count">2<\/span>/);
  assert.match(chips.innerHTML, />&lt;Tmux&gt;&quot;&amp;<span class="count">1<\/span>/);
  pickProject(ui, escaped.toLowerCase());
  assert.match(ui.elements.get('list').innerHTML, /alpha-custom/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /alpha-codex|beta-claude|alpha-zsh/);
  ui.render({ agents: [shell] });
  assert.equal(chips.hidden, true);
});

test('OpenCode renders its CLI icon inside a project view', () => {
  const ui = dashboard();
  ui.render({ agents: [filterSession('opencode', 'work', 'RUNNING', { project: 'Tmux' })] });
  pickProject(ui, 'tmux');
  assert.match(ui.elements.get('list').innerHTML,
    /class="cli sm opencode"[^>]*>.*?src="\/icons\/opencode\.svg"/);
  assert.match(ui.elements.get('meta').textContent, /專案 Tmux/);
});

test('project selection combines agents, hosts and Later, and scopes cards and summary', () => {
  const ui = dashboard();
  const hosts = [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }];
  ui.render({ hosts, agents: [
    filterSession('codex', 'alpha', 'WAIT', { project: ' Tmux ' }),
    filterSession('agy', 'alpha', 'RUNNING', { project: 'tmux' }),
    filterSession('claude', 'beta', 'IDLE', { project: 'TMUX', later: true }),
    filterSession('codex', 'beta', 'RUNNING', { project: 'Minday' }),
    filterSession('zsh', 'alpha', 'SHELL', { project: 'Tmux' }),
  ] });
  const chips = ui.elements.get('project-filters');
  const list = ui.elements.get('list');
  const summary = ui.elements.get('summary');
  assert.match(chips.innerHTML, />Tmux<span class="count">3<\/span>/);
  pickProject(ui, 'tmux');
  assert.match(list.innerHTML, /alpha-codex/);
  assert.match(list.innerHTML, /alpha-agy/);
  assert.match(list.innerHTML, /id="group-later"[\s\S]*beta-claude/);
  assert.doesNotMatch(list.innerHTML, /beta-codex|alpha-zsh/);
  assert.equal(statCount(summary.innerHTML, 'wait'), 1);
  assert.equal(statCount(summary.innerHTML, 'running'), 1);
  assert.match(summary.innerHTML, /稍後 1/);
  assert.match(chips.innerHTML, /data-project-filter="tmux" aria-pressed="true"/);
  pickProject(ui, 'minday');
  assert.match(list.innerHTML, /beta-codex/);
  assert.doesNotMatch(list.innerHTML, /alpha-codex|alpha-agy|beta-claude/);
  assert.equal(statCount(summary.innerHTML, 'running'), 1);
  assert.doesNotMatch(summary.innerHTML, /summary-later/);
  assert.match(ui.elements.get('meta').textContent, /專案 Minday/);
  pickProject(ui, '');
  assert.match(list.innerHTML, /alpha-zsh/);
  assert.equal(statCount(summary.innerHTML, 'wait'), 1);
  assert.equal(statCount(summary.innerHTML, 'running'), 2);
});

test('only repeated tracked projects share a tint across status, hosts and filters', () => {
  const ui = dashboard();
  const hosts = [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }];
  const cory = filterSession('codex', 'alpha', 'IDLE', { project: 'cory', pane: '%1' });
  const parked = filterSession('claude', 'beta', 'IDLE', { project: 'Cory', pane: '%2', later: true });
  const fx = filterSession('codex', 'alpha', 'RUNNING', { project: 'fx', pane: '%3' });
  const olderFx = filterSession('claude', 'beta', 'WAIT', { project: '', repo: 'fx', pane: '%4' });
  const single = filterSession('codex', 'alpha', 'IDLE', { project: 'solo', pane: '%5' });
  const shell = filterSession('zsh', 'alpha', 'SHELL', { project: 'solo', pane: '%6', tracked: false });
  const unnamed = filterSession('codex', 'alpha', 'RUNNING', { project: '', window: 'work', pane: '%7' });
  const otherUnnamed = filterSession('claude', 'beta', 'RUNNING', { project: '', window: 'work', pane: '%8' });
  const agents = [cory, parked, fx, olderFx, single, shell, unnamed, otherUnnamed];
  const tintFor = a => {
    const html = ui.elements.get('list').innerHTML;
    const card = [...html.matchAll(/<article\b[^>]*>/g)]
      .find(([tag]) => tag.includes(`data-key="${ui.context.agentKey(a)}"`));
    return card?.[0].match(/--project-tint: (#[0-9a-f]+)/)?.[1];
  };
  ui.render({ hosts, agents });
  assert.equal(tintFor(cory), '#a78bfa');
  assert.equal(tintFor(parked), tintFor(cory));
  assert.equal(tintFor(fx), '#f0ae57');
  assert.equal(tintFor(olderFx), tintFor(fx));
  for (const row of [single, shell, unnamed, otherUnnamed]) assert.equal(tintFor(row), undefined);

  ui.elements.get('hosts').listeners.click({ target: { closest: () => ({ dataset: { host: 'alpha' } }) } });
  pickProject(ui, 'fx');
  assert.equal(tintFor(cory), undefined);
  assert.equal(tintFor(fx), '#f0ae57');
  pickProject(ui, 'cory');
  assert.equal(tintFor(cory), '#a78bfa');
  assert.equal(tintFor(fx), undefined);
  assert.match(ui.context.cardHtml(cory), /--project-tint: #a78bfa/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /data-key="beta\|/);

  ui.render({ hosts, agents: agents.filter(a => a !== parked).reverse() });
  assert.equal(tintFor(cory), undefined);
  pickProject(ui, 'fx');
  assert.equal(tintFor(fx), '#f0ae57');
});

test('project tints exhaust the palette before reuse and preserve existing colors where possible', () => {
  const { context } = dashboard();
  const assign = (projects, previous = new Map()) => context.assignProjectCardTints(
    projects.flatMap(project => [{ project, tracked: true }, { project, tracked: true }]), previous,
  );
  const first = assign(['fx', 'cory', 'zulu']);
  assert.equal(first.get('fx'), '#f0ae57');
  assert.equal(first.get('cory'), '#a78bfa');
  const five = ['alpha', 'beta', 'cory', 'fx', 'zulu'];
  const distinct = assign(five, first);
  assert.equal(new Set(distinct.values()).size, 5);
  for (const [project, tint] of first) assert.equal(distinct.get(project), tint);

  const six = ['aardvark', ...five];
  const shared = assign(six, distinct);
  assert.equal(shared.size, 6);
  assert.equal(new Set(shared.values()).size, 5);
  for (const [project, tint] of distinct) assert.equal(shared.get(project), tint);
  assert.deepEqual([...assign(six.toReversed(), shared)], [...shared]);
  const removed = five.find(project => !['fx', 'cory'].includes(project) && shared.get(project) !== shared.get('aardvark'));
  const repaired = assign(six.filter(project => project !== removed), shared);
  assert.equal(new Set(repaired.values()).size, 5);

  const unreserved = assign(['alpha', 'cory']);
  assert.equal(unreserved.get('alpha'), '#f0ae57');
  const preferred = assign(['alpha', 'cory', 'fx'], unreserved);
  assert.equal(preferred.get('fx'), '#f0ae57');
  assert.equal(preferred.get('cory'), unreserved.get('cory'));
  assert.equal(new Set(preferred.values()).size, 3);
});

test('project chips and wait notice follow host selection, and wait navigation keeps that selection', () => {
  const ui = dashboard();
  const group = { scrollIntoView() { this.scrolled = true; } };
  ui.document.getElementById = id => id === 'group-wait' ? group : ui.elements.get(id);
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [
    filterSession('codex', 'alpha', 'RUNNING', { project: 'Cory' }), filterSession('claude', 'alpha', 'WAIT'),
    filterSession('pi', 'beta', 'WAIT'), filterSession('codex', 'beta', 'WAIT'),
  ] });
  ui.elements.get('hosts').listeners.click({ target: { closest: () => ({ dataset: { host: 'alpha' } }) } });
  assert.doesNotMatch(ui.elements.get('project-filters').innerHTML, /data-project-filter="beta-pi"/);
  assert.match(ui.elements.get('project-filters').innerHTML, /Cory<span class="count">1/);
  pickProject(ui, 'cory');
  const notice = ui.elements.get('other-project-wait');
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /其他專案有 1 個等你/);
  assert.match(ui.elements.get('hosts').innerHTML, /全部<span class="count">\(4\)/);
  notice.listeners.click();
  assert.equal(notice.hidden, true);
  assert.equal(group.scrolled, true);
  assert.match(ui.elements.get('list').innerHTML, /alpha-claude/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /beta-/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'wait'), 1);
  assert.match(ui.elements.get('project-filters').innerHTML, /data-project-filter="" aria-pressed="true"/);
});

test('wait notice excludes running, review and bare-shell sessions', () => {
  const ui = dashboard();
  ui.render({ agents: [filterSession('codex', 'work', 'RUNNING', { project: 'Cory' }), filterSession('claude'),
    filterSession('pi', 'work', 'IDLE', { pending: true }),
    filterSession('cursor', 'work', 'WAIT', { tracked: false })] });
  pickProject(ui, 'work-codex');
  assert.equal(ui.elements.get('other-project-wait').hidden, true);
});

test('project choice survives reload in the same tab and waits for all progressive host slices', () => {
  const sessionStorage = draftStorage();
  const first = dashboard({ globals: { sessionStorage } });
  const sessions = [filterSession('codex', 'work', 'RUNNING', { project: 'Cory' }), filterSession('claude')];
  first.render({ agents: sessions });
  pickProject(first, 'cory');
  const reloaded = dashboard({ globals: { sessionStorage } });
  reloaded.render({ hosts: [{ name: 'work', ok: true, pending: true }], agents: [] });
  assert.match(reloaded.elements.get('meta').textContent, /專案 [Cc]ory/);
  assert.match(reloaded.elements.get('empty').textContent, /[Cc]ory.*載入中/);
  reloaded.render({ hosts: [{ name: 'fast', ok: true }, { name: 'work', ok: true, pending: true }],
    agents: [filterSession('claude', 'fast')] });
  assert.doesNotMatch(reloaded.elements.get('list').innerHTML, /fast-claude/);
  assert.match(reloaded.elements.get('empty').textContent, /[Cc]ory.*載入中/);
  reloaded.render({ hosts: [{ name: 'work', ok: true }], agents: sessions });
  assert.match(reloaded.elements.get('list').innerHTML, /work-codex/);
  assert.doesNotMatch(reloaded.elements.get('list').innerHTML, /work-claude/);
  assert.match(reloaded.elements.get('project-filters').innerHTML, /data-project-filter="cory" aria-pressed="true"/);
  const otherTab = dashboard();
  otherTab.render({ agents: sessions });
  assert.match(otherTab.elements.get('list').innerHTML, /work-claude/);
  pickProject(reloaded, '');
  assert.equal(sessionStorage.getItem('tmux-attn:project-filter'), null);
});

test('a vanished project falls back to All and removes the stale stored choice', () => {
  const sessionStorage = draftStorage();
  const ui = dashboard({ globals: { sessionStorage } });
  ui.render({ agents: [filterSession('codex', 'work', 'RUNNING', { project: 'Cory' }), filterSession('claude')] });
  pickProject(ui, 'cory');
  ui.render({ agents: [filterSession('claude')] });
  assert.doesNotMatch(ui.elements.get('project-filters').innerHTML, /Cory/);
  assert.match(ui.elements.get('project-filters').innerHTML, /data-project-filter="" aria-pressed="true"/);
  assert.match(ui.elements.get('list').innerHTML, /work-claude/);
  assert.equal(sessionStorage.getItem('tmux-attn:project-filter'), null);
});

test('selecting hosts without the chosen project resets it even if another host is still pending', () => {
  const ui = dashboard();
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true, pending: true }],
    agents: [filterSession('codex', 'alpha', 'RUNNING', { project: 'Cory' }), filterSession('claude', 'alpha')] });
  pickProject(ui, 'cory');
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true, pending: true }],
    agents: [filterSession('claude', 'alpha')] });
  ui.elements.get('hosts').listeners.click({ target: { closest: () => ({ dataset: { host: 'alpha' } }) } });
  assert.match(ui.elements.get('list').innerHTML, /alpha-claude/);
  assert.doesNotMatch(ui.elements.get('meta').textContent, /專案 [Cc]ory/);
});

test('project filtering still works when session storage is blocked and ignores invalid saved values', () => {
  const sessionStorage = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); },
    removeItem() { throw new Error('blocked'); } };
  const ui = dashboard({ globals: { sessionStorage } });
  ui.render({ agents: [filterSession('codex', 'work', 'RUNNING', { project: 'Cory' }), filterSession('claude')] });
  pickProject(ui, 'cory');
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /work-claude/);
  pickProject(ui, '');
  assert.match(ui.elements.get('list').innerHTML, /work-claude/);
  const invalid = dashboard({ globals: { sessionStorage: { getItem: () => '__proto__' } } });
  invalid.render({ agents: [filterSession('codex', 'work', 'RUNNING', { project: 'Cory' }), filterSession('claude')] });
  assert.match(invalid.elements.get('project-filters').innerHTML, /data-project-filter="" aria-pressed="true"/);
});

test('a warm progressive refresh keeps the project choice until a newly added host settles', async () => {
  let round = 0;
  let releaseSlow;
  const slow = new Promise(resolve => { releaseSlow = resolve; });
  const hosts = [{ name: 'fast', ok: true }];
  const ui = dashboard({ allowFleetFetch: true, fetchRequest: async url => {
    if (url === '/api/fleet/plan') return response({ ok: true, hosts });
    const fast = url.includes('name=fast');
    if (round && !fast) await slow;
    return response({ ok: true, hosts: [hosts[fast ? 0 : 1]], agents: round
      ? (fast ? [] : [filterSession('codex', 'slow', 'RUNNING', { project: 'Cory' }), filterSession('claude', 'slow')])
      : [filterSession('codex', 'fast', 'RUNNING', { project: 'Cory' })] });
  } });
  for (let i = 0; i < 8; i++) await settle();
  pickProject(ui, 'cory');
  round = 1;
  hosts.push({ name: 'slow', ok: true });
  const refreshing = ui.context.refresh();
  await settle();
  assert.match(ui.elements.get('meta').textContent, /專案 [Cc]ory/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /slow-claude/);
  ui.setNow(1000);
  releaseSlow();
  await refreshing;
  assert.match(ui.elements.get('project-filters').innerHTML, /data-project-filter="cory" aria-pressed="true"/);
  assert.match(ui.elements.get('list').innerHTML, /slow-codex/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /slow-claude/);
});

test('a missing restored choice clears after the final pending host fails', async () => {
  const sessionStorage = draftStorage();
  sessionStorage.setItem('tmux-attn:project-filter', 'cory');
  let releaseSlow;
  const slow = new Promise(resolve => { releaseSlow = resolve; });
  const ui = dashboard({ allowFleetFetch: true, globals: { sessionStorage }, fetchRequest: async url => {
    if (url === '/api/fleet/plan') return response({ ok: true, hosts: [{ name: 'fast' }, { name: 'slow' }] });
    if (url.includes('name=slow')) { await slow; throw new Error('offline'); }
    return response({ ok: true, hosts: [{ name: 'fast', ok: true }], agents: [filterSession('claude', 'fast')] });
  } });
  await settle();
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /fast-claude/);
  releaseSlow();
  for (let i = 0; i < 8; i++) await settle();
  assert.match(ui.elements.get('list').innerHTML, /fast-claude/);
  assert.equal(sessionStorage.getItem('tmux-attn:project-filter'), null);
});

test('project chips and selection retain last-known-good sessions only until the stale TTL', () => {
  const ui = dashboard();
  const hosts = [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }];
  ui.render({ hosts, agents: [filterSession('codex', 'alpha', 'RUNNING', { project: 'Cory' }), filterSession('claude', 'beta')] });
  pickProject(ui, 'cory');
  const failure = { hosts: [{ name: 'alpha', ok: false }, hosts[1]], agents: [filterSession('claude', 'beta')] };
  ui.setNow(1000);
  ui.render(failure);
  assert.match(ui.elements.get('list').innerHTML, /alpha-codex/);
  assert.match(ui.elements.get('project-filters').innerHTML, /data-project-filter="cory" aria-pressed="true"/);
  ui.setNow(600000);
  ui.render(failure);
  assert.doesNotMatch(ui.elements.get('project-filters').innerHTML, /Cory/);
  assert.match(ui.elements.get('project-filters').innerHTML, /data-project-filter="" aria-pressed="true"/);
  assert.match(ui.elements.get('list').innerHTML, /beta-claude/);
});

test('review cards show the agent icon without restoring host chips or sheet target text', () => {
  const ui = dashboard(() => new Promise(() => {}));
  const current = { ...agent('work-machine', 'IDLE', true, true), cli: 'codex', session: 'build-session' };
  ui.render({ agents: [current] });
  const card = ui.elements.get('list').innerHTML;
  assert.match(card, /class="cli sm codex"[^>]*>.*?src="\/icons\/codex\.svg"/);
  assert.doesNotMatch(card, /class="host tone-/);
  assert.match(card, /class="card-title">未命名專案<\/span>/);
  assert.doesNotMatch(card, /未看|已看/);
  assert.doesNotMatch(card, /class="card-title">%1<\/span>/);
  ui.open(current);
  assert.equal(ui.elements.has('sheet-target'), false);
  assert.equal(ui.elements.get('sheet-title').textContent, '未命名專案');
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'review');
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /\.host\.tone-7|\.sheet-sub \{/);
});

test('cards map every supported coding agent to its icon and skip non-agent panes', () => {
  const ui = dashboard(() => new Promise(() => {}));
  const expected = { claude: 'claude', codex: 'codex', pi: 'pi', agent: 'agent', cursor: 'agent', opencode: 'opencode', grok: 'grok' };
  for (const [cli, icon] of Object.entries(expected)) {
    ui.render({ agents: [{ ...agent('', 'RUNNING'), cli }] });
    assert.match(ui.elements.get('list').innerHTML, new RegExp(`class="cli sm ${icon}"[^>]*>.*?src="/icons/${icon}\\.svg"`), cli);
  }
  for (const cli of ['shell', 'zsh', '', 'constructor', '__proto__', 'toString', 'hasOwnProperty']) {
    ui.render({ agents: [{ ...agent('', 'RUNNING', false), cli }] });
    assert.doesNotMatch(ui.elements.get('list').innerHTML, /class="cli /, `non-agent ${cli}`);
  }
});

function review(project, revision, acknowledged, updated = revision) {
  return { ...agent('work', 'IDLE'), project, pane: `%${project}`, needs_review: true,
    category: revision > acknowledged ? 'review' : 'idle',
    revision, acknowledged, unread: revision > acknowledged, reviewed: revision <= acknowledged,
    pending: revision > acknowledged, updated, preview: { agent: `result ${revision}` } };
}

// The summary shows each state as label + number (no emoji); read the number for one state.
function statCount(html, group) {
  const m = html.match(new RegExp(`data-group="${group}"[^>]*>(?:(?!</button>)[\\s\\S])*?<span class="n">(\\d+)</span>`));
  return m ? Number(m[1]) : null;
}

function response(data, ok = true) {
  return { ok, status: ok ? 200 : 409, json: async () => data };
}

async function settle() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

test('unread results stay in review and viewed results move to idle, newest first', () => {
  const ui = dashboard();
  ui.render({ agents: [review('seen-old', 1, 1, 10), review('unread-old', 2, 0, 20),
    review('seen-new', 3, 3, 40), review('unread-new', 4, 0, 30)] });
  const list = ui.elements.get('list').innerHTML;
  assert.ok(list.indexOf('id="group-review"') < list.indexOf('id="group-idle"'));
  const projects = [...list.matchAll(/<span class="card-title">([^<]+)<\/span>/g)].map(([, value]) => value);
  assert.deepEqual(projects, ['unread-new', 'unread-old', 'seen-new', 'seen-old']);
  assert.match(list, /class="card review unread newest"/);
  assert.match(list, /class="card idle"/);
  assert.doesNotMatch(list, /未看|已看/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 2);
  assert.match(ui.elements.get('summary').innerHTML, /class="l">待看<\/span>/);
  assert.doesNotMatch(ui.elements.get('summary').innerHTML, />未看|>已看|>結果|class="secondary"/);
  assert.match(ui.elements.get('summary').innerHTML, /aria-label="待看 2，跳到待看"/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 2);
});

test('only viewed results disable review navigation and enable idle; legacy pending stays unread', () => {
  const ui = dashboard();
  ui.render({ agents: [review('seen', 1, 1)] });
  const summary = ui.elements.get('summary').innerHTML;
  assert.match(summary, /data-group="review" disabled/);
  assert.equal(statCount(summary, 'review'), 0);
  assert.equal(statCount(summary, 'idle'), 1);
  assert.match(summary, /data-group="idle" title="跳到閒置"/);
  assert.match(summary, /class="l">待看<\/span>/);
  ui.render({ agents: [agent('legacy', 'IDLE', true, true)] });
  assert.match(ui.elements.get('list').innerHTML, /class="card review unread newest"/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 0);
  ui.render({ agents: [] });
  assert.match(ui.elements.get('summary').innerHTML, /data-group="review" disabled/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 0);
  assert.match(ui.elements.get('summary').innerHTML, /class="l">待看<\/span>/);
});

test('later sessions leave the Web idle count and appear in a collapsed group', () => {
  const ui = dashboard();
  const parked = { ...review('tomorrow', 2, 2), later: true };
  ui.render({ agents: [parked, review('now', 2, 2)] });
  const list = ui.elements.get('list').innerHTML;
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
  assert.match(ui.elements.get('summary').innerHTML, /class="summary-later" data-later-jump aria-label="稍後 1，展開並跳到稍後"/);
  assert.match(list, /<details class="later-group" id="group-later">/);
  assert.match(list, /<svg class="ico ico-archive"[\s\S]*?<\/svg>稍後 <span class="count">1<\/span>/);
  assert.match(list, /<\/summary><div class="later-cards">.*aria-label="移回 tomorrow".*<\/div><\/details>/s);
  assert.match(list, /aria-label="放到稍後 now"/);
  assert.match(list, /class="card-later" data-later="1"[^>]*><svg/);
  assert.doesNotMatch(list, /class="card-later"[^>]*>稍後|class="card-later"[^>]*>移回/);
  assert.match(ui.elements.get('hosts').innerHTML, /^$/);
  ui.render({ agents: [review('now', 2, 2)] });
  assert.doesNotMatch(ui.elements.get('summary').innerHTML, /summary-later/);
});

test('later header count follows host filters and opens the collapsed group', () => {
  const ui = dashboard();
  const group = { open: false, style: {}, scrollIntoView() { this.scrolled = true; } };
  ui.document.getElementById = id => id === 'group-later' ? group : ui.elements.get(id);
  const hosts = [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }];
  ui.render({ hosts, agents: [
    { ...review('one', 2, 2), host: 'alpha', later: true },
    { ...review('two', 2, 2), host: 'beta', later: true },
  ] });
  assert.match(ui.elements.get('summary').innerHTML, /稍後 2，展開並跳到稍後/);
  ui.elements.get('hosts').listeners.click({ target: {
    closest: () => ({ dataset: { host: 'alpha' } }),
  } });
  assert.match(ui.elements.get('summary').innerHTML, /稍後 1，展開並跳到稍後/);
  ui.elements.get('summary').listeners.click({ target: {
    closest: selector => selector === '[data-later-jump]' ? {} : null,
  } });
  assert.equal(group.open, true);
  assert.equal(group.scrolled, true);
  ui.render({ hosts, agents: [{ ...review('one', 2, 2), host: 'alpha', later: true }] });
  assert.match(ui.elements.get('list').innerHTML, /id="group-later" open/);
  assert.doesNotMatch(ui.elements.get('summary').innerHTML, /class="stat active"/);
});

test('cold load failures leave the skeleton and allow a later retry', async () => {
  let failed = true;
  const loading = [];
  const ui = dashboard({ allowFleetFetch: true, fetchRequest: async url => {
    if (failed) throw new Error('offline');
    if (url === '/api/fleet/plan') return response({ ok: true, hosts: [] });
    throw new Error('unexpected request');
  }, document: { body: { classList: { add() {}, remove() {}, toggle: (name, on) => loading.push([name, on]) } } } });
  for (let i = 0; i < 8; i++) await settle();
  assert.equal(ui.elements.get('error').hidden, false);
  assert.deepEqual(loading.at(-1), ['is-loading', false]);
  failed = false;
  await ui.context.refresh();
  assert.equal(ui.elements.get('error').hidden, true, ui.elements.get('error').textContent);
  assert.equal(ui.elements.get('clock').dataset.state, 'live');
});

test('a stalled first request times out and releases refresh for retry', async () => {
  const timers = [];
  let calls = 0;
  const ui = dashboard({ allowFleetFetch: true, globals: {
    setTimeout: callback => { timers.push(callback); return timers.length; },
    clearTimeout() {},
  }, fetchRequest: async url => {
    if (url === '/api/fleet/plan' && ++calls > 1) return response({ ok: true, hosts: [] });
    return new Promise(() => {});
  } });
  timers[0]();
  for (let i = 0; i < 8; i++) await settle();
  assert.match(ui.elements.get('error').textContent, /逾時/);
  await ui.context.refresh();
  assert.equal(calls, 2);
  assert.equal(ui.elements.get('error').hidden, true);
});

test('first load consumes the fleet plan request started in the page head', async () => {
  const agentRow = review('early', 2, 2);
  const calls = [];
  let hostFetched;
  const hostDone = new Promise(resolve => { hostFetched = resolve; });
  const ui = dashboard({
    allowFleetFetch: true,
    window: {
      initialFleetPlanRequest: Promise.resolve({
        res: response({ ok: true, hosts: [{ name: 'work', source: 'local' }], version: 'abc' }),
      }),
    },
    fetchRequest: async (url) => {
      calls.push(url);
      assert.equal(url, '/api/fleet/host?name=work');
      hostFetched();
      return response({
        ok: true,
        version: 'abc',
        summary: { wait: 0, review: 1, running: 0, idle: 0, tracked: 1, untracked: 0 },
        hosts: [{ name: 'work', ok: true, source: 'local' }],
        agents: [agentRow],
      });
    },
  });
  await hostDone;
  for (let i = 0; i < 8; i++) await settle();
  assert.match(ui.elements.get('list').innerHTML, /early/);
  assert.equal(ui.context.window.initialFleetPlanRequest, null);
  assert.deepEqual(calls, ['/api/fleet/host?name=work']);
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.ok(html.indexOf('id="early-fleet-request"') < html.indexOf('fonts.googleapis.com'));
  assert.match(html, /initialFleetPlanRequest/);
});

test('progressive refresh paints a fast host without treating pending peers as versionless', async () => {
  const hubVersion = '5d18590aaaaa';
  let releaseSlow;
  const slow = new Promise(resolve => { releaseSlow = resolve; });
  let sawSlow;
  const slowStarted = new Promise(resolve => { sawSlow = resolve; });
  const ui = dashboard({
    allowFleetFetch: true,
    fetchRequest: async (url) => {
      if (url === '/api/fleet/plan') {
        return response({
          ok: true,
          hosts: [
            { name: 'fast', source: 'peer' },
            { name: 'slow', source: 'peer' },
          ],
          version: hubVersion,
        });
      }
      if (url.includes('name=fast')) {
        return response({
          ok: true,
          version: hubVersion,
          summary: { wait: 1, review: 0, running: 0, idle: 0, tracked: 1, untracked: 0 },
          hosts: [{ name: 'fast', ok: true, source: 'peer', version: hubVersion }],
          agents: [{ ...review('fast-card', 2, 2), host: 'fast' }],
        });
      }
      if (url.includes('name=slow')) {
        sawSlow();
        await slow;
        return response({
          ok: true,
          version: hubVersion,
          summary: { wait: 0, review: 0, running: 1, idle: 0, tracked: 1, untracked: 0 },
          hosts: [{ name: 'slow', ok: true, source: 'peer', version: hubVersion }],
          agents: [{ ...agent('slow', 'RUNNING'), project: 'slow-card', pane: '%slow', updated: 1 }],
        });
      }
      throw new Error('unexpected ' + url);
    },
  });
  await slowStarted;
  await settle();
  assert.match(ui.elements.get('list').innerHTML, /fast-card/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /slow-card/);
  assert.match(ui.elements.get('hosts').innerHTML, /pending/);
  assert.equal(ui.elements.get('update-hint').hidden, true);
  assert.equal(ui.elements.get('update-hint').innerHTML, '');
  releaseSlow();
  for (let i = 0; i < 8; i++) await settle();
  assert.match(ui.elements.get('list').innerHTML, /slow-card/);
  assert.doesNotMatch(ui.elements.get('hosts').innerHTML, /pending/);
  assert.equal(ui.elements.get('update-hint').hidden, true);
});

test('later icon needs two taps to save and two taps to restore', async () => {
  const calls = [];
  const ui = dashboard(async (url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return response({ ok: true, later: calls.length === 1 });
  });
  const current = review('tomorrow', 2, 2);
  ui.render({ agents: [current] });
  const clickLater = () => ui.elements.get('list').listeners.click({ target: {
    closest: selector => selector === '.card[data-key]' ? { dataset: { key: ui.context.agentKey(current) } }
      : selector === '[data-later]' ? {} : null,
  } });
  clickLater();
  await settle();
  assert.equal(calls.length, 0);
  assert.match(ui.context.cardHtml(current), /class="card-later armed" data-later="1" aria-label="再按一次確認稍後 tomorrow"/);
  assert.match(ui.context.cardHtml(current), /class="later-label">確認稍後/);
  clickLater();
  await settle();
  assert.equal(calls[0].url, '/api/later');
  assert.deepEqual(calls[0].body, { action: 'add', host: 'work', pane: '%tomorrow', pid: '123', revision: 2 });
  assert.match(ui.elements.get('list').innerHTML, /id="group-later"/);
  clickLater();
  await settle();
  assert.equal(calls.length, 1);
  assert.match(ui.context.cardHtml(current), /class="card-later armed" data-later="1" aria-label="再按一次確認移回 tomorrow"/);
  clickLater();
  await settle();
  assert.equal(calls[1].body.action, 'remove');
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /id="group-later"/);
});

test('later confirmation expires, and arming a different session cancels the first', async () => {
  let now = 0;
  const timers = [];
  const FakeDate = class extends Date { static now() { return now; } };
  const calls = [];
  const ui = dashboard({
    globals: { Date: FakeDate, setTimeout: (fn, ms) => timers.push({ fn, at: now + ms }) },
    fetchRequest: async (url, options) => {
      calls.push({ url, body: JSON.parse(options.body) });
      return response({ ok: true, later: true });
    },
  });
  const first = review('first', 2, 2);
  const second = review('second', 2, 2);
  ui.render({ agents: [first, second] });
  const tap = agent => ui.context.onLater(agent);
  await tap(first);
  now = 5000;
  timers[0].fn();
  assert.doesNotMatch(ui.context.cardHtml(first), /card-later armed/);
  await tap(first);
  assert.equal(calls.length, 0);
  await tap(second);
  assert.doesNotMatch(ui.context.cardHtml(first), /card-later armed/);
  assert.match(ui.context.cardHtml(second), /card-later armed/);
  await tap(second);
  assert.deepEqual(calls.map(call => call.body.pane), ['%second']);
});

test('a newly reviewed revision needs its own two taps', async () => {
  const calls = [];
  const ui = dashboard(async (url, options) => {
    calls.push(JSON.parse(options.body));
    return response({ ok: true, later: true });
  });
  const old = review('task', 2, 2);
  ui.render({ agents: [old] });
  await ui.context.onLater(old);
  const newer = review('task', 3, 3);
  ui.render({ agents: [newer] });
  await ui.context.onLater(newer);
  assert.equal(calls.length, 0);
  assert.match(ui.context.cardHtml(newer), /card-later armed/);
  await ui.context.onLater(newer);
  assert.deepEqual(calls.map(call => call.revision), [3]);
});

test('keyboard focus stays on the later button when confirmation changes its markup', async () => {
  const focused = [];
  let ui;
  const doc = {
    querySelector(selector) {
      if (!selector.startsWith('.card[data-key=')) return null;
      return {
        classList: { contains: () => false },
        contains: node => node === ui.document.activeElement,
        set outerHTML(_) {},
        querySelector: inner => ({ focus: () => focused.push(inner) }),
      };
    },
  };
  ui = dashboard({ document: doc });
  const current = review('keyboard', 2, 2);
  ui.render({ agents: [current] });
  ui.document.activeElement = { closest: selector => selector === '[data-later]' ? {} : null };
  await ui.context.onLater(current);
  assert.deepEqual(focused, ['[data-later]']);
});

test('sheet later control is an icon and also requires confirmation', async () => {
  const calls = [];
  const ui = dashboard(async (url, options) => {
    calls.push(url);
    return response(url === '/api/later' ? { ok: true, later: true }
      : { ok: true, preview: { agent: 'result' }, revision: 2, viewable: true });
  });
  const current = review('sheet', 2, 2);
  ui.render({ agents: [current] });
  ui.open(current);
  const button = ui.elements.get('sheet-later');
  assert.match(button.innerHTML, /^<svg/);
  assert.equal(button.className, 'sheet-later');
  button.listeners.click();
  assert.equal(calls.filter(url => url === '/api/later').length, 0);
  assert.equal(button.className, 'sheet-later armed');
  assert.match(button.innerHTML, /確認稍後/);
  button.listeners.click();
  await settle();
  assert.equal(calls.filter(url => url === '/api/later').length, 1);
});

test('review and idle counts reflect only selected hosts', () => {
  const ui = dashboard();
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [
    { ...review('alpha-unread', 2, 0), host: 'alpha' },
    { ...review('alpha-seen', 1, 1), host: 'alpha' },
    { ...review('beta-seen', 1, 1), host: 'beta' },
  ] });
  const click = name => ui.elements.get('hosts').listeners.click({
    target: { closest: () => ({ dataset: { host: name } }) },
  });
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 2);
  click('alpha');
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
  click('alpha');
  click('beta');
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 0);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /alpha-unread|alpha-seen/);
  click('');
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 2);
});

test('successful rendered preview acknowledges its exact version and newer fleet content stays unread', async () => {
  const calls = [];
  let resolvePreview;
  const ui = dashboard((url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    if (url === '/api/preview') return new Promise(resolve => { resolvePreview = resolve; });
    assert.match(ui.elements.get('sheet-preview').innerHTML, /displayed version 2/);
    return Promise.resolve(response({ ok: true, revision: 3, acknowledged: 2 }));
  });
  const current = review('task', 2, 0);
  ui.render({ agents: [current] });
  ui.open(current);
  ui.render({ agents: [review('task', 3, 0)] });
  resolvePreview(response({ ok: true, preview: { agent: 'displayed version 2' }, revision: 2, viewable: true }));
  await settle();
  assert.deepEqual(calls.map(call => call.url), ['/api/preview', '/api/ack']);
  assert.equal(calls[1].body.revision, 2);
  assert.deepEqual(calls[1].body, { host: 'work', pane: '%task', pid: '123', revision: 2 });
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /displayed version 2/);
  assert.match(ui.elements.get('sheet-title').textContent, /^task/);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'idle');
  ui.close();
  assert.match(ui.elements.get('list').innerHTML, /review unread/);
});

test('successful acknowledgement moves result into idle, survives stale fleet and does not repeat', async () => {
  const calls = [];
  const ui = dashboard(async (url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    return response(url === '/api/preview'
      ? { ok: true, preview: { agent: 'result' }, revision: 2, viewable: true }
      : { ok: true, acknowledged: 2 });
  });
  const current = { ...review('task', 2, 0), emoji: '👀', reason: '已完成，尚未查看（背景工作仍在運行）' };
  ui.render({ agents: [current] });
  ui.open(current);
  await settle();
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 0);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
  assert.match(ui.elements.get('summary').innerHTML, /data-group="review" disabled/);
  assert.match(ui.elements.get('list').innerHTML, /class="card idle selected"/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /class="emoji"/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /未看|已看/);
  assert.match(ui.elements.get('list').innerHTML, /已完成，已查看（背景工作仍在運行）/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /尚未查看|id="group-review"/);
  assert.equal(current.reason, '已完成，尚未查看（背景工作仍在運行）');
  assert.equal(current.emoji, '👀');
  assert.equal(ui.elements.get('sheet-reason').textContent, '已完成，已查看（背景工作仍在運行）');
  assert.match(ui.elements.get('sheet-title').textContent, /^task/);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'idle');
  ui.render({ agents: [current] });
  ui.refreshPreview();
  await settle();
  assert.equal(calls.filter(call => call.url === '/api/ack').length, 1);
  ui.close();
  ui.open(current);
  await settle();
  assert.match(ui.elements.get('sheet-title').textContent, /^task/);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'idle');
  assert.equal(ui.elements.get('sheet-reason').textContent, '已完成，已查看（背景工作仍在運行）');
});

test('failed acknowledgement stays unread and retries only on explicit refresh or reopen', async () => {
  let ackAttempts = 0;
  const ui = dashboard(async url => {
    if (url === '/api/preview') return response({ ok: true, preview: { agent: 'result' }, revision: 2, viewable: true });
    if (url === '/api/message') return response({ ok: true, text: 'result' });
    ackAttempts += 1;
    return response({ ok: ackAttempts > 1, error: 'offline', acknowledged: 2 }, ackAttempts > 1);
  });
  const current = review('task', 2, 0);
  ui.render({ agents: [current] });
  ui.open(current);
  await settle();
  assert.match(ui.elements.get('sheet-status').textContent, /儲存失敗/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  ui.render({ agents: [current] });
  await settle();
  assert.equal(ackAttempts, 1);
  ui.refreshPreview();
  await settle();
  assert.equal(ackAttempts, 2);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 0);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
});

test('history shows a message\'s attachments under that message only', async () => {
  const ui = dashboard({ globals: { URLSearchParams }, fetchRequest: async url => {
    if (url !== '/api/preview') return response({ ok: true });
    return response({ ok: true, revision: 1, viewable: false, preview: {
      users: ['看這張', '另一則'],
      attachments: [[{ id: 'id-a.jpg', name: 'a.jpg', kind: 'image' }], []],
      agent: 'ok',
    } });
  } });
  const current = review('task', 2, 0);
  ui.render({ agents: [current] });
  ui.open(current);
  await new Promise(resolve => setImmediate(resolve));
  const html = ui.elements.get('sheet-preview').innerHTML;
  const chip = html.indexOf('class="sent-attachment image"');
  assert.ok(chip > html.indexOf('看這張'), 'chip sits in the first message');
  assert.ok(chip < html.indexOf('另一則'), 'and before the second message, not under it');
  assert.match(html, /class="sent-attachment image"[^>]*href="\/api\/upload-file\?[^"]*id=id-a\.jpg/);
  assert.equal((html.match(/class="sent-attachments"/g) || []).length, 1);
  ui.close();
});

test('failed, cached, empty or action-needed previews never acknowledge', async () => {
  for (const data of [
    { ok: false, error: 'changed', revision: 2, viewable: true },
    { ok: true, preview: {}, revision: 2, viewable: false },
    { ok: true, preview: { agent: 'cached old result' }, revision: 2, viewable: false },
    { ok: true, preview: { agent: 'waiting approval' }, revision: 2, viewable: false },
    { ok: true, preview: { agent: 'legacy result' } },
  ]) {
    const calls = [];
    const ui = dashboard(async url => {
      calls.push(url);
      return response(data, data.ok);
    });
    const current = review('task', 2, 0);
    ui.render({ agents: [current] });
    ui.open(current);
    await settle();
    assert.deepEqual(calls.filter(url => url !== '/api/message'), ['/api/preview']);
    assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
    if (data.viewable === false) {
      assert.equal(ui.elements.get('sheet-status').textContent, '最新內容尚未就緒，請稍後重新整理。');
      assert.equal(ui.elements.get('sheet-status').className, 'sheet-feedback');
    }
  }
});

test('not-ready feedback only appears for unread review results with explicit viewable false', async () => {
  for (const current of [agent('work', 'WAIT', true, true), review('seen', 1, 1)]) {
    const ui = dashboard(async () => response({ ok: true, preview: { agent: 'content' }, revision: 1, viewable: false }));
    ui.render({ agents: [current] });
    ui.open(current);
    await settle();
    assert.equal(ui.elements.get('sheet-status').textContent, '');
  }
  const current = agent('legacy', 'IDLE', true, true);
  const ui = dashboard(async () => response({ ok: true, preview: { agent: 'legacy content' } }));
  ui.render({ agents: [current] });
  ui.open(current);
  await settle();
  assert.equal(ui.elements.get('sheet-status').textContent, '');
});

test('closed and switched sheets ignore late preview responses without acknowledging or showing errors', async () => {
  for (const switchSheet of [false, true]) {
    const calls = [];
    const pending = [];
    const ui = dashboard((url, options) => {
      calls.push({ url, body: JSON.parse(options.body) });
      return new Promise(resolve => pending.push(resolve));
    });
    const first = review('first', 1, 0);
    const second = review('second', 2, 0);
    ui.render({ agents: [first, second] });
    ui.open(first);
    if (switchSheet) ui.open(second);
    else ui.close();
    pending[0](response({ ok: true, preview: { agent: 'stale first' }, revision: 1, viewable: true }));
    await settle();
    assert.equal(calls.filter(call => call.url === '/api/ack').length, 0);
    assert.doesNotMatch(ui.elements.get('sheet-preview').innerHTML, /stale first/);
    assert.equal(ui.elements.get('sheet-status').textContent, '');
  }
});

test('refreshing or reopening the same version waits for its in-flight acknowledgement', async () => {
  for (const reopen of [false, true]) {
    for (const ok of [false, true]) {
      let resolveAck;
      let ackCalls = 0;
      const current = { ...review('task', 2, 0), reason: '已完成，尚未查看' };
      const ui = dashboard(url => {
        if (url === '/api/ack') {
          ackCalls += 1;
          return new Promise(resolve => { resolveAck = resolve; });
        }
        return Promise.resolve(response({ ok: true, preview: { agent: 'version 2' }, revision: 2, viewable: true }));
      });
      ui.render({ agents: [current] });
      ui.open(current);
      await settle();
      if (reopen) { ui.close(); ui.open(current); }
      else ui.refreshPreview();
      await settle();
      resolveAck(response({ ok, acknowledged: ok ? 2 : 0 }, ok));
      await settle();
      assert.equal(ackCalls, 1);
      assert.equal(ui.elements.get('sheet-title').textContent, 'task');
      assert.equal(ui.elements.get('sheet-title').dataset.state, ok ? 'idle' : 'review');
      assert.equal(ui.elements.get('sheet-reason').textContent, ok ? '已完成，已查看' : current.reason);
      assert.match(ui.elements.get('sheet-preview').innerHTML, /version 2/);
      if (!ok) assert.match(ui.elements.get('sheet-status').textContent, /儲存失敗/);
    }
  }
});

test('late acknowledgement updates its result without changing a different open sheet', async () => {
  let resolveAck;
  const first = { ...review('first', 1, 0), reason: 'first reason' };
  const second = { ...review('second', 2, 0), reason: 'second reason' };
  const ui = dashboard((url, options) => {
    const body = JSON.parse(options.body);
    if (url === '/api/ack') return new Promise(resolve => { resolveAck = resolve; });
    return Promise.resolve(response({ ok: true, preview: { agent: body.pane },
      revision: body.pane === first.pane ? 1 : 2, viewable: body.pane === first.pane }));
  });
  ui.render({ agents: [first, second] });
  ui.open(first);
  await settle();
  ui.open(second);
  await settle();
  resolveAck(response({ ok: true, acknowledged: 1 }));
  await settle();
  assert.equal(ui.elements.get('sheet-title').textContent, 'second');
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'review');
  assert.equal(ui.elements.get('sheet-reason').textContent, 'second reason');
  assert.match(ui.elements.get('sheet-preview').innerHTML, /%second/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
});

test('polling keeps open sheet content and metadata stable until explicit refresh', async () => {
  let revision = 1;
  let previews = 0;
  const ui = dashboard(async url => {
    if (url === '/api/ack') return response({ ok: true, acknowledged: revision });
    if (url === '/api/message') return response({ ok: true, text: `full result ${revision}` });
    previews += 1;
    return response({ ok: true, preview: { agent: `full result ${revision}` }, revision, viewable: true });
  });
  const current = { ...review('task', 1, 0), reason: 'first reason', branch: 'first branch' };
  ui.render({ agents: [current] });
  ui.open(current);
  await settle();
  revision = 2;
  ui.render({ agents: [{ ...review('task', 2, 0), reason: 'second reason', branch: 'second branch' }] });
  assert.equal(previews, 1);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /full result 1/);
  assert.equal(ui.elements.get('sheet-reason').textContent, 'first reason');
  assert.match(ui.elements.get('sheet-env').innerHTML, /first branch/);
  assert.match(ui.elements.get('sheet-refresh-label').textContent, /有新訊息/);
  ui.refreshPreview();
  await settle();
  assert.equal(previews, 2);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /full result 2/);
  assert.equal(ui.elements.get('sheet-reason').textContent, 'second reason');
});

test('acknowledgement waits for content to paint and skips hidden or closed sheets', async () => {
  for (const state of ['open', 'closed', 'hidden']) {
    const frames = [];
    const calls = [];
    const ui = dashboard(async url => {
      calls.push(url);
      return response(url === '/api/preview'
        ? { ok: true, preview: { agent: 'rendered result' }, revision: 1, viewable: true }
        : { ok: true, acknowledged: 1 });
    }, callback => frames.push(callback));
    const current = review('task', 1, 0);
    ui.render({ agents: [current] });
    ui.open(current);
    await settle();
    assert.match(ui.elements.get('sheet-preview').innerHTML, /rendered result/);
    assert.deepEqual(calls.filter(url => url !== '/api/message'), ['/api/preview']);
    // Opening also schedules transcript focus; no acknowledgement until two content frames.
    while (frames.length > 1) frames.shift()();
    frames.shift()();
    if (state === 'closed') ui.close();
    if (state === 'hidden') ui.visibility('hidden');
    frames.shift()();
    await settle();
    assert.equal(calls.filter(url => url === '/api/ack').length, state === 'open' ? 1 : 0);
  }
});

test('opening the sheet focuses the transcript, not the reply box, so no keyboard pops up', () => {
  const ui = dashboard();
  const focused = [];
  for (const id of ['sheet-text', 'sheet-preview']) ui.elements.get(id).focus = () => focused.push(id);
  const current = review('task', 1, 0);
  ui.render({ agents: [current] });
  ui.open(current);
  assert.deepEqual(focused, ['sheet-preview']);
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /<div class="sheet-preview" id="sheet-preview" tabindex="0"/);
  assert.doesNotMatch(html, /<textarea[^>]*\bautofocus\b/);
});

test('preview network failure preserves unread and can retry on reopen', async () => {
  let attempts = 0;
  const calls = [];
  const ui = dashboard(async url => {
    calls.push(url);
    if (url === '/api/preview' && attempts++ === 0) throw new Error('offline');
    return response(url === '/api/preview'
      ? { ok: true, preview: { agent: 'result' }, revision: 1, viewable: true }
      : { ok: true, acknowledged: 1 });
  });
  const current = review('task', 1, 0);
  ui.render({ agents: [current] });
  ui.open(current);
  await settle();
  assert.match(ui.elements.get('sheet-status').textContent, /預覽載入失敗/);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 1);
  assert.deepEqual(calls, ['/api/preview']);
  ui.close();
  ui.open(current);
  await settle();
  assert.deepEqual(calls, ['/api/preview', '/api/preview', '/api/message', '/api/ack']);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'review'), 0);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'idle'), 1);
});

test('transient host failure retains last-known-good sessions until stale TTL expires', () => {
  const ui = dashboard();
  ui.setNow(1000);
  ui.render({
    hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }],
    agents: [agent('alpha', 'WAIT'), agent('beta', 'RUNNING')],
  });
  assert.match(ui.elements.get('hosts').innerHTML, /全部<span class="count">\(2\)/);

  ui.setNow(11000);
  ui.render({
    hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: false, error: 'TimeoutError' }],
    agents: [agent('alpha', 'WAIT')],
  });
  assert.match(ui.elements.get('hosts').innerHTML, /全部<span class="count">\(2\)/);
  assert.match(ui.elements.get('hosts').innerHTML, /beta stale<span class="count">\(1\)/);
  assert.match(ui.elements.get('list').innerHTML, /group-running/);

  ui.setNow(50000);
  ui.render({
    hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: false, error: 'TimeoutError' }],
    agents: [agent('alpha', 'WAIT')],
  });
  assert.match(ui.elements.get('hosts').innerHTML, /全部<span class="count">\(1\)/);
  assert.match(ui.elements.get('hosts').innerHTML, /beta offline<span class="count">\(0\)/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /group-running/);
});

test('reply composer has no microphone control or speech-recognition code', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /sheet-mic|voice-hint|SpeechRecognition|webkitSpeechRecognition|getUserMedia|麥克風/);
  const ui = dashboard();
  assert.equal(ui.elements.has('sheet-mic'), false);
  assert.equal(ui.elements.has('voice-hint'), false);
  assert.doesNotMatch(ui.elements.get('sheet-text').placeholder || html.match(/<textarea[^>]*>/)[0], /語音|麥克風/);
});

const flush = () => new Promise(resolve => setTimeout(resolve, 0));
const imageFile = (name, type = 'image/jpeg', outSize = 1000) => ({ name, type, size: 1000, outSize });
const submitEvent = () => ({ preventDefault() {} });

const PEER_OUTDATED = 'peer is running an older tmux-attn without this feature';

function uploader({ failFor = [], holdUploads = false, holdSend = false, holdPrepare = false, outdatedPeer = false } = {}) {
  const calls = [];
  const revoked = [];
  const held = [];
  const heldSends = [];
  const heldPrepares = [];
  const ui = dashboard({
    globals: { URL: { createObjectURL: file => `blob:${file.name}`, revokeObjectURL: url => revoked.push(url) } },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      const body = JSON.parse(options.body);
      calls.push({ url, body });
      if (url === '/api/upload') {
        const name = body.data.replace(/^b64-/, '');
        const reply = outdatedPeer
          ? { ok: false, status: 502, json: async () => ({ ok: false, error: PEER_OUTDATED }) }
          : failFor.includes(name)
          ? { ok: false, status: 400, json: async () => ({ ok: false, error: 'unsupported image type' }) }
          : { ok: true, status: 200, json: async () => ({ ok: true, id: `id-${name}` }) };
        if (!holdUploads) return reply;
        return new Promise(resolve => held.push(() => resolve(reply)));
      }
      const sent = { ok: true, status: 200, json: async () => ({ ok: true }) };
      if (url === '/api/send' && holdSend) return new Promise(resolve => heldSends.push(() => resolve(sent)));
      return sent;
    },
  });
  ui.context.prepareImage = async file => {
    if (holdPrepare) await new Promise(resolve => heldPrepares.push(resolve));
    return { tag: file.name, size: file.outSize };
  };
  ui.context.blobToBase64 = async blob => `b64-${blob.tag || blob.name}`;
  const current = { ...agent('lab', 'WAIT'), project: 'demo' };
  ui.render({ agents: [current] });
  ui.open(current);
  const pick = async files => {
    ui.elements.get('sheet-file').files = files;
    await ui.elements.get('sheet-file').listeners.change();
    await flush();
  };
  const submit = async () => { await ui.elements.get('sheet-form').listeners.submit(submitEvent()); await flush(); };
  const sends = () => calls.filter(call => call.url === '/api/send');
  const uploads = () => calls.filter(call => call.url === '/api/upload');
  const chips = () => ui.elements.get('sheet-attachments').innerHTML;
  const chipKeys = () => [...chips().matchAll(/data-key="([^"]+)"/g)].map(([, key]) => key);
  const remove = key => ui.elements.get('sheet-attachments').listeners.click({
    target: { closest: () => ({ dataset: { key } }) },
  });
  return { ui, calls, revoked, held, heldSends, heldPrepares, current, pick, submit, sends, uploads, chips, chipKeys, remove };
}

test('attached images upload to the pane host and their ids ride along with the message', async () => {
  const t = uploader();
  await t.pick([imageFile('a.jpg'), imageFile('b.png', 'image/png')]);
  assert.deepEqual(t.uploads().map(call => call.body), [
    { host: 'lab', pane: '%1', pid: '123', data: 'b64-a.jpg' },
    { host: 'lab', pane: '%1', pid: '123', data: 'b64-b.png' },
  ]);
  assert.equal(t.chipKeys().length, 2);
  assert.doesNotMatch(t.chips(), /uploading|error/);
  t.ui.elements.get('sheet-text').value = 'look at these';
  await t.submit();
  assert.equal(t.sends().length, 1);
  assert.deepEqual(t.sends()[0].body,
    { host: 'lab', pane: '%1', pid: '123', text: 'look at these', submit: true, images: ['id-a.jpg', 'id-b.png'],
      attachments: [{ id: 'id-a.jpg', name: 'a.jpg', kind: 'image' }, { id: 'id-b.png', name: 'b.png', kind: 'image' }] });
  assert.equal(t.chipKeys().length, 0);
  assert.deepEqual(t.revoked.sort(), ['blob:a.jpg', 'blob:b.png']);
});

test('dragging and dropping files onto the composer uploads them and ignores plain text drags', async () => {
  const t = uploader();
  const form = t.ui.elements.get('sheet-form');
  const classes = new Set();
  form.classList = {
    add: cls => classes.add(cls),
    remove: cls => classes.delete(cls),
    toggle: (cls, on) => (on ? classes.add(cls) : classes.delete(cls)),
  };

  let textPrevented = false;
  form.listeners.dragover({
    dataTransfer: { types: ['text/plain'], files: [] },
    preventDefault() { textPrevented = true; },
  });
  assert.equal(textPrevented, false);
  assert.equal(classes.has('drag-over'), false);

  let enterPrevented = false;
  const dt = { types: ['Files'], files: [], dropEffect: 'none' };
  form.listeners.dragenter({ dataTransfer: dt, preventDefault() { enterPrevented = true; } });
  form.listeners.dragenter({ dataTransfer: dt, preventDefault() {} }); // nested child enter
  form.listeners.dragleave({ dataTransfer: dt }); // leave outer into child
  assert.equal(enterPrevented, true);
  assert.equal(classes.has('drag-over'), true, 'drag-over persists across nested composer children');

  form.listeners.dragover({ dataTransfer: dt, preventDefault() {} });
  assert.equal(dt.dropEffect, 'copy');

  form.listeners.dragleave({ dataTransfer: dt });
  assert.equal(classes.has('drag-over'), false);

  let dropPrevented = false;
  form.listeners.dragenter({ dataTransfer: dt, preventDefault() {} });
  assert.equal(classes.has('drag-over'), true);
  form.listeners.drop({
    dataTransfer: {
      types: ['Files'],
      files: [imageFile('drop.png', 'image/png'), { name: 'notes.md', type: 'text/markdown', size: 120 }],
    },
    preventDefault() { dropPrevented = true; },
  });
  await flush();
  assert.equal(dropPrevented, true);
  assert.equal(classes.has('drag-over'), false);
  assert.equal(t.chipKeys().length, 2);
  assert.deepEqual(t.uploads().map(call => call.body), [
    { host: 'lab', pane: '%1', pid: '123', data: 'b64-notes.md', filename: 'notes.md' },
    { host: 'lab', pane: '%1', pid: '123', data: 'b64-drop.png' },
  ]);
});

test('an image alone is a valid message', async () => {
  const t = uploader();
  await t.pick([imageFile('only.jpg')]);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.images, ['id-only.jpg']);
  assert.equal(t.sends()[0].body.text, '');
});

test('sending waits for in-flight uploads instead of dropping them', async () => {
  const t = uploader({ holdUploads: true });
  await t.pick([imageFile('slow.jpg')]);
  assert.match(t.chips(), /attachment uploading/);
  t.ui.elements.get('sheet-text').value = 'hi';
  await t.submit();
  assert.equal(t.sends().length, 0);
  assert.match(t.ui.elements.get('sheet-status').textContent, /上傳中/);
  t.held.forEach(release => release());
  await flush();
  assert.doesNotMatch(t.chips(), /uploading/);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.images, ['id-slow.jpg']);
});

test('a failed upload blocks sending until the image is removed', async () => {
  const t = uploader({ failFor: ['bad.jpg'] });
  await t.pick([imageFile('ok.jpg'), imageFile('bad.jpg')]);
  assert.match(t.chips(), /attachment error/);
  t.ui.elements.get('sheet-text').value = 'hi';
  await t.submit();
  assert.equal(t.sends().length, 0);
  assert.match(t.ui.elements.get('sheet-status').textContent, /unsupported image type|上傳失敗/);
  t.remove(t.chipKeys()[1]);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.images, ['id-ok.jpg']);
});

test('unsupported files are rejected and at most 30 attachments stay attached', async () => {
  const t = uploader();
  await t.pick([imageFile('notes.exe', 'application/octet-stream'), ...Array.from({length: 31}, (_, i) => imageFile(`${i}.jpg`))]);
  assert.equal(t.uploads().length, 30);
  assert.equal(t.chipKeys().length, 30);
  assert.match(t.ui.elements.get('sheet-status').textContent, /只支援圖片/);
  await t.pick([imageFile('extra.jpg')]);
  assert.equal(t.uploads().length, 30);
  assert.match(t.ui.elements.get('sheet-status').textContent, /最多 30 個/);
});

test('text and Office files upload unchanged with filenames and mix with images', async () => {
  const t = uploader();
  await t.pick([imageFile('photo.jpg'), imageFile('筆記.TXT', ''), imageFile('report.docx', 'application/zip'), imageFile('data.xlsx', '')]);
  assert.equal(t.uploads().length, 4);
  assert.deepEqual(t.uploads().filter(call => call.body.filename).map(call => call.body.filename), ['筆記.TXT', 'report.docx', 'data.xlsx']);
  assert.match(t.chips(), /筆記.TXT/);
  assert.match(t.chips(), /attachment-file/);
  assert.equal((t.chips().match(/<img /g) || []).length, 1);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.images, ['id-photo.jpg']);
  assert.deepEqual(t.sends()[0].body.files, ['id-筆記.TXT', 'id-report.docx', 'id-data.xlsx']);
  assert.deepEqual(t.revoked, ['blob:photo.jpg']);
});

test('a document alone can be sent, unsupported formats stay out and filenames are escaped', async () => {
  const t = uploader();
  await t.pick([imageFile('bad.exe', 'text/plain'), imageFile('malware.dll', ''), imageFile('<notes>.md', '')]);
  assert.equal(t.uploads().length, 1);
  assert.match(t.chips(), /&lt;notes&gt;.md/);
  assert.doesNotMatch(t.chips(), /<notes>/);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.files, ['id-<notes>.md']);
  assert.equal(t.sends()[0].body.text, '');
});

test('pdf zip and code files upload alongside images', async () => {
  const t = uploader();
  await t.pick([
    imageFile('photo.jpg'),
    imageFile('notes.pdf', 'application/pdf'),
    imageFile('bundle.zip', 'application/zip'),
    imageFile('main.py', ''),
  ]);
  assert.equal(t.uploads().length, 4);
  assert.deepEqual(t.uploads().filter(call => call.body.filename).map(call => call.body.filename),
    ['notes.pdf', 'bundle.zip', 'main.py']);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.images, ['id-photo.jpg']);
  assert.deepEqual(t.sends()[0].body.files, ['id-notes.pdf', 'id-bundle.zip', 'id-main.py']);
});

test('video files upload with filenames and mix with images', async () => {
  const t = uploader();
  await t.pick([
    imageFile('photo.jpg'),
    imageFile('clip.mp4', 'video/mp4'),
    imageFile('demo.webm', ''),
    imageFile('reel.MOV', 'video/quicktime'),
  ]);
  assert.equal(t.uploads().length, 4);
  assert.deepEqual(t.uploads().filter(call => call.body.filename).map(call => call.body.filename),
    ['clip.mp4', 'demo.webm', 'reel.MOV']);
  await t.submit();
  assert.deepEqual(t.sends()[0].body.images, ['id-photo.jpg']);
  assert.deepEqual(t.sends()[0].body.files, ['id-clip.mp4', 'id-demo.webm', 'id-reel.MOV']);
});

test('all listed text and Office extensions accept empty browser MIME types', async () => {
  for (const ext of ['txt', 'md', 'csv', 'tsv', 'json', 'log', 'xml', 'yaml', 'yml', 'ini', 'cfg', 'toml', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'pdf', 'zip', 'py', 'ts', 'odt', 'mp4', 'webm', 'mov']) {
    const t = uploader();
    await t.pick([imageFile(`file.${ext}`, '')]);
    assert.equal(t.uploads().length, 1, ext);
    assert.equal(t.uploads()[0].body.filename, `file.${ext}`);
  }
});

test('documents upload at 50 MB and larger ones block sending', async () => {
  const t = uploader();
  const limit = 50 * 1024 * 1024;
  await t.pick([{ name: 'max.docx', type: '', size: limit }]);
  await t.pick([{ name: 'huge.docx', type: '', size: limit + 1 }]);
  assert.deepEqual(t.uploads().map(call => call.body.filename), ['max.docx']);
  assert.match(t.chips(), /attachment error file/);
  assert.match(t.chips(), /附件太大（上限 50MB）/);
  await t.submit();
  assert.equal(t.sends().length, 0);
  t.remove(t.chipKeys()[1]);
  assert.deepEqual(t.revoked, []);
});

test('document uploads preserve wait, failure and closed-sheet guards', async () => {
  const t = uploader({ holdUploads: true });
  await t.pick([imageFile('notes.txt', '')]);
  await t.submit();
  assert.equal(t.sends().length, 0);
  assert.match(t.ui.elements.get('sheet-status').textContent, /附件上傳中/);
  t.ui.close();
  t.held.forEach(release => release());
  await flush();
  assert.equal(t.chipKeys().length, 0);
  assert.deepEqual(t.revoked, []);
  const failed = uploader({ failFor: ['bad.docx'] });
  await failed.pick([imageFile('bad.docx', '')]);
  await failed.submit();
  assert.equal(failed.sends().length, 0);
});

test('closing the sheet discards attachments and ignores late upload results', async () => {
  const t = uploader({ holdUploads: true });
  await t.pick([imageFile('late.jpg')]);
  t.ui.close();
  assert.deepEqual(t.revoked, ['blob:late.jpg']);
  assert.equal(t.chipKeys().length, 0);
  t.held.forEach(release => release());
  await flush();
  assert.equal(t.chipKeys().length, 0);
  t.ui.open(t.current);
  assert.equal(t.chipKeys().length, 0);
});

test('an image that is still too large after downscaling is rejected before any upload', async () => {
  const t = uploader();
  await t.pick([imageFile('huge.png', 'image/png', 50 * 1024 * 1024 + 1)]);
  assert.equal(t.uploads().length, 0);
  assert.match(t.chips(), /attachment error/);
  t.ui.elements.get('sheet-text').value = 'hi';
  await t.submit();
  assert.equal(t.sends().length, 0);
});

test('the wait-for-upload notice goes away once uploads finish', async () => {
  const t = uploader({ holdUploads: true });
  await t.pick([imageFile('slow.jpg')]);
  t.ui.elements.get('sheet-text').value = 'hi';
  await t.submit();
  assert.match(t.ui.elements.get('sheet-status').textContent, /上傳中/);
  t.held.forEach(release => release());
  await flush();
  assert.equal(t.ui.elements.get('sheet-status').textContent, '');
});

test('images cannot be added while a send is in flight', async () => {
  const t = uploader({ holdSend: true });
  await t.pick([imageFile('a.jpg')]);
  const pending = t.ui.elements.get('sheet-form').listeners.submit(submitEvent());
  await flush();
  assert.equal(t.ui.elements.get('sheet-attach').disabled, true);
  assert.equal(t.ui.elements.get('sheet-paste').disabled, true);
  t.heldSends.forEach(release => release());
  await pending;
  assert.equal(t.ui.elements.get('sheet-attach').disabled, false);
  assert.equal(t.ui.elements.get('sheet-paste').disabled, false);
});

test('pasting an image into the composer attaches it; plain text paste stays native', async () => {
  const t = uploader();
  const form = t.ui.elements.get('sheet-form');

  let textPrevented = false;
  form.listeners.paste({
    clipboardData: { files: [], items: [] },
    preventDefault() { textPrevented = true; },
  });
  assert.equal(textPrevented, false);
  assert.equal(t.chipKeys().length, 0);

  let imagePrevented = false;
  form.listeners.paste({
    clipboardData: {
      files: [imageFile('clip.png', 'image/png')],
      items: [],
    },
    preventDefault() { imagePrevented = true; },
  });
  await flush();
  assert.equal(imagePrevented, true);
  assert.equal(t.chipKeys().length, 1);
  assert.deepEqual(t.uploads().map(call => call.body), [
    { host: 'lab', pane: '%1', pid: '123', data: 'b64-clip.png' },
  ]);
});

test('the paste button inserts clipboard text and explains when clipboard read is unavailable', async () => {
  const t = uploader();
  t.ui.context.navigator.clipboard = {
    async readText() { return 'from clipboard'; },
  };
  await t.ui.elements.get('sheet-paste').listeners.click();
  await flush();
  assert.equal(t.ui.elements.get('sheet-text').value, 'from clipboard');

  t.ui.elements.get('sheet-text').value = '';
  t.ui.context.navigator.clipboard = {};
  await t.ui.elements.get('sheet-paste').listeners.click();
  await flush();
  assert.match(t.ui.elements.get('sheet-status').textContent, /無法讀取剪貼簿|無法貼上|長按/);
  assert.equal(t.ui.elements.get('sheet-text').value, '');
});

test('a sheet closed while an image is still being prepared never uploads it', async () => {
  const t = uploader({ holdPrepare: true });
  await t.pick([imageFile('late.jpg')]);
  t.ui.close();
  t.heldPrepares.forEach(release => release());
  await flush();
  assert.equal(t.uploads().length, 0);
});

// ---- full-message reader -------------------------------------------------

function fakeBrowser(startHash = '') {
  const listeners = {};
  const entries = [{ hash: startHash, state: null }];
  let index = 0;
  const state = {
    get hash() { return entries[index].hash; },
    get stack() { return entries.slice(0, index + 1).map(entry => entry.hash); },
    get hist() { return entries.slice(0, index + 1).map(entry => entry.state); },
    selection: '',
  };
  const hashFor = url => new URL(url, 'https://dashboard.test/' + state.hash).hash;
  const push = (hash, entryState) => {
    entries.splice(++index, entries.length, { hash, state: entryState });
  };
  const fireNavigation = previousHash => {
    const hashChanged = previousHash !== state.hash;
    listeners.popstate?.({ state: entries[index].state });
    if (hashChanged) setTimeout(() => listeners.hashchange?.(), 0);
  };
  return {
    state,
    listeners,
    window: {
      addEventListener(type, fn) { listeners[type] = fn; },
      getSelection: () => ({ toString: () => state.selection }),
      location: {
        pathname: '/', search: '',
        get hash() { return state.hash; },
        set hash(value) {
          const previousHash = state.hash;
          if (value === previousHash) return;
          push(value, null);
          fireNavigation(previousHash);
        },
      },
      history: {
        get state() { return entries[index].state; },
        get length() { return entries.length; },
        pushState(histState, _title, url) {
          push(hashFor(url), histState);
        },
        replaceState(histState, _title, url) {
          entries[index] = { hash: hashFor(url), state: histState };
        },
        back() { this.go(-1); },
        forward() { this.go(1); },
        go(delta) {
          setTimeout(() => {
            const destination = index + delta;
            if (destination === index || destination < 0 || destination >= entries.length) return;
            const previousHash = state.hash;
            index = destination;
            fireNavigation(previousHash);
          }, 0);
        },
      },
    },
  };
}

const jsonReply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
const PREVIEW = { ok: true, revision: 3, viewable: false,
  preview: { users: ['first prompt', 'second prompt'], agent: 'agent answer '.repeat(30) } };

function readerSetup({ message, preview = PREVIEW, send, upload, globals = {}, startHash = '', clipboard, storage } = {}) {
  const calls = [];
  const browser = fakeBrowser(startHash);
  const ui = dashboard({
    window: browser.window,
    globals: { ...globals, ...(storage ? { sessionStorage: storage } : {}) },
    navigator: clipboard ? { clipboard } : {},
    fetchRequest: async (url, options) => {
      const body = JSON.parse(options.body);
      calls.push({ url, body });
      if (url === '/api/preview') return jsonReply(typeof preview === 'function' ? preview(body) : preview);
      if (url === '/api/send' && send) return send(body);
      if (url === '/api/upload' && upload) return upload(body);
      if (url === '/api/message') {
        return message ? message(body) : jsonReply({ ok: true, role: body.role, text: `FULL ${body.role} ${body.index}`, chars: 14, truncated: false });
      }
      return jsonReply({ ok: true });
    },
  });
  const current = { ...agent('lab', 'WAIT'), project: 'demo' };
  const el = id => ui.elements.get(id);
  const line = (role, index) => ({ dataset: { role, index: String(index) } });
  const tap = (role, index, extra = {}) => el('sheet-preview').listeners.click({
    target: { closest: selector => selector === 'a[href]' ? (extra.link ? {} : null) : selector === '.preview-line[data-role]' ? line(role, index) : null },
  });
  const settle = async () => { await flush(); await flush(); };
  const messages = () => calls.filter(call => call.url === '/api/message');
  return { ui, el, calls, browser, current, tap, settle, messages };
}

async function openSheetWithPreview(t) {
  t.ui.render({ agents: [t.current] });
  t.ui.open(t.current);
  await t.settle();
}

test('sheet messages become tappable only once the full preview has loaded', async () => {
  const t = readerSetup();
  t.ui.render({ agents: [{ ...t.current, preview: { users: ['card prompt'], agent: 'card agent' } }] });
  t.ui.open({ ...t.current, preview: { users: ['card prompt'], agent: 'card agent' } });
  assert.doesNotMatch(t.el('sheet-preview').innerHTML, /data-role/);
  await t.settle();
  const html = t.el('sheet-preview').innerHTML;
  assert.match(html, /data-role="user" data-index="0"/);
  assert.match(html, /data-role="user" data-index="1"/);
  assert.match(html, /data-role="agent" data-index="0"/);
  assert.equal((html.match(/class="open-full"/g) || []).length, 3);
});

test('tapping a message opens the reader on a history entry and loads its full text', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.browser.state.hash, '#/m/lab/%251/123/agent/0');
  assert.equal(t.browser.state.stack.length, 3);
  assert.equal(t.browser.window.history.state.attnReader, 1);
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.el('reader-title').textContent, 'demo');
  assert.match(t.el('reader-sub').textContent, /Agent 回覆/);
  assert.match(t.el('reader-sub').textContent, /14 字/);
  assert.match(t.el('reader-body').innerHTML, /FULL agent 0/);
  assert.deepEqual(t.messages()[0].body, {
    host: 'lab', pane: '%1', pid: '123', role: 'agent', index: 0,
    sig: Array.from('agent answer '.repeat(30)).slice(0, 200).join(''),
  });
  await t.tap('user', 1);
  await t.settle();
  assert.equal(t.browser.state.stack.length, 3, 'switching messages keeps one reader entry');
  assert.equal(t.messages()[1].body.sig, 'second prompt');
  assert.equal(t.el('reader-title').textContent, 'demo');
  assert.match(t.el('reader-sub').textContent, /你的訊息/);
});

test('the browser back button closes the reader but keeps the sheet', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  await t.tap('user', 0);
  await t.settle();
  t.browser.window.history.back();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.el('sheet-root').hidden, false);
  assert.equal(t.browser.state.hash, '');
});

test('Back and Forward restore one layer at a time and keep it tied to the current card', async () => {
  const t = readerSetup();
  const other = { ...t.current, pane: '%2', project: 'other' };
  const history = t.browser.window.history;
  t.ui.render({ agents: [t.current, other] });
  t.ui.open(t.current);
  await t.settle();
  await t.tap('agent', 0);
  await t.el('reader-back').listeners.click();
  await t.settle();
  t.ui.close();
  t.ui.open(other);
  await t.settle();
  assert.match(t.el('sheet-title').textContent, /other/);
  await t.tap('agent', 0);
  assert.match(t.browser.state.hash, /%252/);
  assert.equal(history.length, 3, 'the new card replaces the old Forward branch');
  history.back();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.el('sheet-root').hidden, false);
  assert.match(t.el('sheet-title').textContent, /other/);
  history.back();
  await t.settle();
  assert.equal(t.el('sheet-root').hidden, true);
  assert.equal(t.browser.state.hash, '');
  history.forward();
  await t.settle();
  assert.equal(t.el('sheet-root').hidden, false);
  assert.equal(t.el('reader-root').hidden, true);
  assert.match(t.el('sheet-title').textContent, /other/);
  history.forward();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, false);
  assert.match(t.browser.state.hash, /%252/);
  assert.equal(history.length, 3, 'history traversal never adds an entry');
});

test('a direct reader link waits for the fleet and closing its layers cannot reopen it', async () => {
  const hash = '#/m/lab/%251/123/agent/0';
  const t = readerSetup({ startHash: hash });
  t.ui.render({ agents: [], hosts: [{ name: 'lab', ok: true, pending: true }] });
  assert.equal(t.browser.state.hash, hash);
  t.ui.render({ agents: [t.current], hosts: [{ name: 'lab', ok: true }] });
  await t.settle();
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.browser.window.history.length, 1);
  t.el('reader-back').listeners.click();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.el('sheet-root').hidden, false);
  assert.equal(t.browser.state.hash, '');
  t.ui.close();
  await t.settle();
  assert.equal(t.el('sheet-root').hidden, true);
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.browser.window.history.length, 1);
});

test('opening a different card while reading removes the old reader from Forward history', async () => {
  const t = readerSetup();
  const other = { ...t.current, pane: '%2', project: 'other' };
  t.ui.render({ agents: [t.current, other] });
  t.ui.open(t.current);
  await t.settle();
  await t.tap('agent', 0);
  t.ui.open(other);
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.match(t.el('sheet-title').textContent, /other/);
  assert.equal(t.browser.window.history.length, 2);
  t.browser.window.history.forward();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.browser.state.hash, '');
  assert.match(t.el('sheet-title').textContent, /other/);
});

async function assertCloseGestureRestoresSheet(gesture) {
  const t = readerSetup();
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.browser.state.stack.length, 3);
  await gesture(t);
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.browser.state.stack.length, 2);
  assert.equal(t.el('sheet-root').hidden, false);
}

test('the reader back button pops the history entry it pushed', async () => {
  await assertCloseGestureRestoresSheet(t => t.el('reader-back').listeners.click());
});

test('Escape closes only the reader, then the sheet', async () => {
  await assertCloseGestureRestoresSheet(t => t.ui.document.listeners.keydown({ key: 'Escape' }));
});

test('taps on links and text selections do not open the reader', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  await t.tap('agent', 0, { link: true });
  assert.equal(t.browser.state.hash, '');
  t.browser.state.selection = 'some selected words';
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.browser.state.hash, '');
  assert.equal(t.browser.state.stack.length, 2);
  assert.equal(t.messages().length, 1, 'only the background reply prefetch was sent');
});

test('a conversation that moved on shows a recoverable message instead of the wrong text', async () => {
  const t = readerSetup({ message: () => jsonReply({ ok: false, error: 'content changed; refresh preview' }, 409) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /已有新內容/);
  assert.match(t.el('reader-body').innerHTML, /data-retry/);
  assert.equal(t.el('reader-copy').disabled, true);
});

test('failed loads can be retried', async () => {
  let attempts = 0;
  const t = readerSetup({ message: body => ++attempts <= 2
    ? jsonReply({ ok: false, error: 'peer message failed: URLError' }, 502)
    : jsonReply({ ok: true, role: body.role, text: 'second try', chars: 10, truncated: false }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /peer message failed/);
  await t.el('reader-body').listeners.click({ target: { closest: selector => selector === '[data-retry]' ? {} : null } });
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /second try/);
  assert.equal(t.el('reader-copy').disabled, false);
});

test('truncated messages say how much is shown', async () => {
  const t = readerSetup({ message: body => jsonReply({ ok: true, role: body.role, text: 'x'.repeat(50), chars: 300000, truncated: true }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /reader-note/);
  assert.match(t.el('reader-body').innerHTML, /300000/);
});

test('a late response after the reader closed is ignored', async () => {
  let release;
  const t = readerSetup({ message: body => new Promise(resolve => { release = () => resolve(jsonReply({ ok: true, role: body.role, text: 'LATE', chars: 4, truncated: false })); }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  t.browser.window.history.back();
  await t.settle();
  release();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /LATE/);
});

test('closing the sheet closes the reader and leaves no history entry behind', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  t.ui.close();
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.browser.state.stack.length, 1);
  assert.equal(t.browser.state.hash, '');
});

test('the reader contains the same composer and preserves the draft on back navigation', async () => {
  const t = readerSetup();
  let focused = 0;
  t.el('sheet-text').focus = () => { focused += 1; };
  await openSheetWithPreview(t);
  const form = t.el('sheet-form');
  t.el('sheet-text').value = 'draft reply';
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(form.parentNode, t.el('reader-compose'));
  assert.equal(form.hidden, true, 'reader opens in reading mode with the composer collapsed');
  assert.equal(t.el('reader-reply-trigger').hidden, false);
  assert.equal(t.el('reader-reply-trigger').textContent, '繼續回覆');
  assert.equal(t.el('sheet-text').value, 'draft reply');
  assert.equal(t.ui.elements.has('reader-reply'), false);
  assert.equal(focused, 0, 'opening a message does not bring up the keyboard');
  t.el('sheet-text').value += ' from the reader';
  t.browser.window.history.back();
  await t.settle();
  assert.equal(form.parentNode, t.el('sheet-panel'));
  assert.equal(form.hidden, false);
  assert.equal(t.el('sheet-text').value, 'draft reply from the reader');
});

test('reader reply trigger expands the shared composer and Escape collapses it first', async () => {
  const t = readerSetup();
  const focused = [];
  t.el('sheet-text').focus = () => { focused.push('text'); };
  t.el('reader-reply-trigger').focus = () => { focused.push('trigger'); };
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.el('sheet-form').hidden, true);
  assert.equal(t.el('reader-reply-trigger').textContent, '回覆');
  focused.length = 0;
  await t.el('reader-reply-trigger').listeners.click();
  await flush();
  assert.equal(t.el('sheet-form').hidden, false);
  assert.equal(t.el('reader-reply-trigger').hidden, true);
  assert.equal(t.el('reader-compose-collapse').hidden, false);
  assert.deepEqual(focused, ['text']);
  t.el('sheet-text').value = 'keep me';
  t.el('sheet-text').listeners.input();
  t.ui.document.listeners.keydown({ key: 'Escape' });
  await t.settle();
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.el('sheet-form').hidden, true);
  assert.equal(t.el('reader-reply-trigger').hidden, false);
  assert.equal(t.el('sheet-text').value, 'keep me');
  assert.ok(focused.includes('trigger'));
  await t.el('reader-reply-trigger').listeners.click();
  await flush();
  assert.equal(t.el('sheet-form').hidden, false);
  assert.equal(t.el('sheet-text').value, 'keep me');
  t.ui.document.listeners.keydown({ key: 'Escape' });
  await t.settle();
  t.ui.document.listeners.keydown({ key: 'Escape' });
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
});

test('Escape closes table viewer before collapsing the reader composer', async () => {
  const t = readerSetup({ message: () => jsonReply({
    ok: true, role: 'agent',
    text: 'FULL agent 0',
    chars: 12, truncated: false,
  }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  // Inject a wide table card into the loaded reader body HTML path via helper.
  const table = '<table><tr><th>A</th><th>B</th><th>C</th></tr><tr><td>1</td><td>2</td><td>3</td></tr></table>';
  const wrapped = t.ui.context.wrapWideMarkdownTables(table);
  const fullHtml = wrapped.match(/<div class="md-table-full">([\s\S]*?)<\/div>/)[1];
  await t.el('reader-reply-trigger').listeners.click();
  await flush();
  t.ui.context.openTableViewerFromCard({
    dataset: { tableRows: '2', tableCols: '3' },
    querySelector: selector => selector === '.md-table-full' ? { innerHTML: fullHtml } : null,
  });
  assert.equal(t.el('table-viewer').hidden, false);
  assert.equal(t.el('reader-root').inert, true);
  t.ui.document.listeners.keydown({ key: 'Escape' });
  assert.equal(t.el('table-viewer').hidden, true);
  assert.equal(t.el('reader-root').inert, false);
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.el('sheet-form').hidden, false, 'composer stays expanded after closing the table');
  t.ui.document.listeners.keydown({ key: 'Escape' });
  assert.equal(t.el('sheet-form').hidden, true);
  assert.equal(t.el('reader-root').hidden, false);
});

test('wide markdown tables become summary cards with a full-table viewer', () => {
  const ui = dashboard();
  const table = '<table><tr><th>A</th><th>B</th><th>C</th></tr>'
    + '<tr><td>one</td><td>two</td><td>three</td></tr></table>';
  const narrow = '<table><tr><th>A</th><th>B</th></tr><tr><td>one</td><td>two</td></tr></table>';
  const wrapped = ui.context.wrapWideMarkdownTables(`<p>hi</p>${table}<p>x</p>${narrow}`);
  assert.match(wrapped, /md-table-card/);
  assert.match(wrapped, /查看完整表格/);
  assert.match(wrapped, /2 列 × 3 欄/);
  assert.match(wrapped, /one · two · three/);
  assert.equal((wrapped.match(/md-table-card/g) || []).length, 1);
  assert.match(wrapped, /<table><tr><th>A<\/th><th>B<\/th><\/tr>/);
  assert.equal(ui.context.wrapWideMarkdownTables(narrow), narrow);

  const fullHtml = wrapped.match(/<div class="md-table-full">([\s\S]*?)<\/div>/)[1];
  const card = {
    dataset: { tableRows: '2', tableCols: '3' },
    querySelector: selector => selector === '.md-table-full' ? { innerHTML: fullHtml } : null,
  };
  ui.context.openTableViewerFromCard(card);
  assert.equal(ui.elements.get('table-viewer').hidden, false);
  assert.match(ui.elements.get('table-viewer-body').innerHTML, /<table>/);
  assert.match(ui.elements.get('table-viewer-title').textContent, /2×3/);
  ui.document.listeners.keydown({ key: 'Escape' });
  assert.equal(ui.elements.get('table-viewer').hidden, true);
  assert.equal(ui.elements.get('table-viewer-body').innerHTML, '');
});

test('wide markdown tables render inline on desktop widths and stay cards on phones', () => {
  const html = readFileSync(join(__dirname, '..', 'web', 'index.html'), 'utf8');
  const media = html.match(/@media \(min-width: 720px\) \{\s*\.md-table-card[\s\S]*?\n    \}/);
  assert.ok(media, 'desktop media block for md-table-card exists');
  assert.match(media[0], /\.md-table-open, \.md-table-preview \{ display: none; \}/);
  assert.match(media[0], /\.md-table-full \{ display: block; \}/);
  assert.match(html, /\.md-table-full \{ display: none; \}/, 'phones keep the collapsed card');
});

test('sending directly from the reader returns to the dashboard route', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  const timers = [];
  t.ui.context.setTimeout = (fn, ms) => timers.push({ fn, ms });
  t.el('sheet-text').value = 'reply in place';
  await t.el('sheet-form').listeners.submit(submitEvent());
  await t.settle();
  assert.deepEqual(t.calls.find(call => call.url === '/api/send').body,
    { host: 'lab', pane: '%1', pid: '123', text: 'reply in place', submit: true, images: [] });
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.el('sheet-root').hidden, true);
  assert.equal(t.el('sheet-root').inert, false);
  assert.equal(t.browser.state.hash, '');
  assert.equal(t.browser.state.stack.length, 1);
  assert.equal(t.el('sheet-form').parentNode, t.el('sheet-panel'));
  assert.equal(t.el('sheet-text').value, '');
  t.ui.render({ agents: [t.current] });
  assert.match(t.el('list').innerHTML, /class="sent-tag">已送出/);
  assert.equal(timers.some(timer => timer.ms === 280), false);
  assert.equal(t.el('sheet-send').disabled, false);
});

test('reader uploads and sends mixed attachments using the shared composer', async () => {
  const revoked = [];
  let release;
  const t = readerSetup({ globals: { URL: { createObjectURL: file => `blob:${file.name}`, revokeObjectURL: url => revoked.push(url) } },
    upload: body => body.filename
      ? new Promise(resolve => { release = () => resolve(jsonReply({ ok: true, id: 'document.txt' })); })
      : jsonReply({ ok: true, id: 'image.png' }) });
  t.ui.context.prepareImage = async file => file;
  t.ui.context.blobToBase64 = async file => `b64-${file.name}`;
  await openSheetWithPreview(t);
  t.el('sheet-file').files = [imageFile('draft.txt', ''), imageFile('image.png')];
  t.el('sheet-file').listeners.change();
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.el('sheet-form').parentNode, t.el('reader-compose'));
  assert.match(t.el('sheet-attachments').innerHTML, /uploading/);
  await t.el('sheet-form').listeners.submit(submitEvent());
  assert.equal(t.calls.some(call => call.url === '/api/send'), false);
  release();
  await t.settle();
  assert.doesNotMatch(t.el('sheet-attachments').innerHTML, /uploading/);
  const chips = t.el('sheet-attachments').innerHTML;
  t.el('reader-back').listeners.click();
  await t.settle();
  assert.equal(t.el('sheet-attachments').innerHTML, chips);
  await t.tap('agent', 0);
  await t.settle();
  await t.el('sheet-form').listeners.submit(submitEvent());
  const sent = t.calls.find(call => call.url === '/api/send').body;
  assert.deepEqual(sent.images, ['image.png']);
  assert.deepEqual(sent.files, ['document.txt']);
  await t.settle();
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.el('sheet-root').hidden, true);
  assert.equal(t.el('sheet-attachments').hidden, true);
  assert.deepEqual(revoked, ['blob:image.png']);
});

test('a failed reader send preserves the draft and can be retried in place', async () => {
  let attempts = 0;
  const t = readerSetup({ send: () => ++attempts === 1
    ? jsonReply({ ok: false, error: 'pane not found' }, 409) : jsonReply({ ok: true }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  t.el('sheet-text').value = 'keep my reply';
  await t.el('sheet-form').listeners.submit(submitEvent());
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.el('sheet-form').parentNode, t.el('reader-compose'));
  assert.equal(t.el('sheet-status').textContent, 'pane not found');
  assert.equal(t.el('sheet-text').value, 'keep my reply');
  assert.equal(t.el('sheet-send').disabled, false);
  await t.el('sheet-form').listeners.submit(submitEvent());
  await t.settle();
  assert.equal(attempts, 2);
  assert.equal(t.el('reader-root').hidden, true);
  assert.equal(t.el('sheet-root').hidden, true);
});

test('composer sends long messages past 8,000 chars and rejects text over MAX_SEND_CHARS without posting', async () => {
  const t = readerSetup({ send: () => jsonReply({ ok: true }) });
  await openSheetWithPreview(t);
  const longText = '長'.repeat(50000);
  t.el('sheet-text').value = longText;
  await t.el('sheet-form').listeners.submit(submitEvent());
  await t.settle();
  const sent = t.calls.find(call => call.url === '/api/send');
  assert.equal(sent.body.text, longText);

  await openSheetWithPreview(t);
  const hugeText = 'x'.repeat(200001);
  t.el('sheet-text').value = hugeText;
  await t.el('sheet-form').listeners.submit(submitEvent());
  assert.equal(t.calls.filter(call => call.url === '/api/send').length, 1);
  assert.match(t.el('sheet-status').textContent, /200,000/);
  assert.equal(t.el('sheet-text').value, hugeText);
});

test('typing the next draft during a reader send preserves the new text', async () => {
  let release;
  const t = readerSetup({ send: () => new Promise(resolve => { release = () => resolve(jsonReply({ ok: true })); }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  t.el('sheet-text').value = 'submitted reply';
  const pending = t.el('sheet-form').listeners.submit(submitEvent());
  t.el('sheet-text').value = 'my next draft';
  await t.el('sheet-form').listeners.submit(submitEvent());
  assert.equal(t.calls.filter(call => call.url === '/api/send').length, 1);
  release();
  await pending;
  assert.equal(t.el('sheet-text').value, 'my next draft');
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.el('sheet-send').disabled, false);
});

test('opening another message after a successful sheet send is not closed by a delayed callback', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  const timers = [];
  t.ui.context.setTimeout = (fn, ms) => timers.push({ fn, ms });
  t.el('sheet-text').value = 'reply';
  await t.el('sheet-form').listeners.submit(submitEvent());
  assert.equal(t.el('sheet-root').hidden, true);
  assert.equal(timers.some(timer => timer.ms === 280), false);
  t.ui.open(t.current);
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  timers.forEach(timer => timer.fn());
  assert.equal(t.el('reader-root').hidden, false);
  assert.equal(t.el('sheet-form').parentNode, t.el('reader-compose'));
});

test('a reload on a reader link reopens the sheet and the message once the session list arrives', async () => {
  const t = readerSetup({ startHash: '#/m/lab/%251/123/agent/0' });
  assert.equal(t.messages().length, 0);
  t.ui.render({ agents: [t.current] });
  await t.settle();
  assert.equal(t.el('sheet-root').hidden, false);
  assert.equal(t.el('reader-root').hidden, false);
  assert.match(t.el('reader-body').innerHTML, /FULL agent 0/);
  assert.equal(t.messages()[0].body.sig, '');
  t.ui.render({ agents: [t.current] });
  await t.settle();
  assert.equal(t.messages().length, 1);
});

test('a reader link to a session that no longer exists is dropped', async () => {
  for (const hash of ['#/m/lab/%259/999/agent/0', '#/m/broken', '#/m/lab/%251/123/robot/0', '#/m/lab/%251/123/user/-1']) {
    const t = readerSetup({ startHash: hash });
    t.ui.render({ agents: [t.current] });
    await t.settle();
    assert.equal(t.el('reader-root').hidden, true, hash);
    assert.equal(t.browser.state.hash, '', hash);
    assert.equal(t.messages().length, 0, hash);
  }
});

test('copy puts the full text on the clipboard and reports failure when it cannot', async () => {
  const written = [];
  const t = readerSetup({ clipboard: { writeText: async text => { written.push(text); } } });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  await t.el('reader-copy').listeners.click();
  assert.deepEqual(written, ['FULL agent 0']);
  assert.equal(t.el('reader-status').textContent, '已複製');
  const plain = readerSetup();
  await openSheetWithPreview(plain);
  await plain.tap('agent', 0);
  await plain.settle();
  await plain.el('reader-copy').listeners.click();
  assert.equal(plain.el('reader-status').textContent, '無法複製');
});

test('forward navigation to a reader link reopens the sheet and message from a clean state', async () => {
  const t = readerSetup();
  const other = { ...agent('lab', 'WAIT'), pane: '%2', pid: '456', project: 'other' };
  t.ui.render({ agents: [t.current, other] });
  t.ui.open(t.current);
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  t.browser.window.history.back();
  await t.settle();
  t.ui.close();
  await t.settle();
  t.ui.open(other);
  await t.settle();
  t.el('sheet-text').value = 'draft meant for the other session';
  t.browser.window.location.hash = '#/m/lab/%251/123/agent/0';
  await t.settle();
  assert.equal(t.el('reader-title').textContent, 'demo');
  assert.match(t.el('reader-sub').textContent, /Agent 回覆/);
  assert.equal(t.el('sheet-text').value, '');
});

test('a reloaded reader link still notices that the conversation moved on', async () => {
  const store = new Map();
  const storage = { getItem: key => (store.has(key) ? store.get(key) : null), setItem: (key, value) => store.set(key, String(value)) };
  const first = readerSetup({ storage });
  await openSheetWithPreview(first);
  await first.tap('user', 1);
  await first.settle();
  const reloaded = readerSetup({ storage, startHash: '#/m/lab/%251/123/user/1' });
  reloaded.ui.render({ agents: [reloaded.current] });
  await reloaded.settle();
  assert.equal(reloaded.messages()[0].body.sig, 'second prompt');
});

test('a moved-on user message offers no retry that could show a different prompt', async () => {
  const t = readerSetup({ message: () => jsonReply({ ok: false, error: 'content changed; refresh preview' }, 409) });
  await openSheetWithPreview(t);
  await t.tap('user', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /重新點選/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /data-retry/);
});

test('text still syncing from the hook is labelled as partial', async () => {
  const t = readerSetup({ message: body => jsonReply({ ok: true, role: body.role, text: 'clipped…', chars: 8, truncated: true, partial: true }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /還在同步/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /僅顯示前/);
});

test('a pending reply prefetch shows the preview immediately and is shared with the reader', async () => {
  let release;
  const t = readerSetup({ message: () => new Promise(resolve => {
    release = () => resolve(jsonReply({ ok: true, text: 'complete reply', chars: 14 }));
  }) });
  await openSheetWithPreview(t);
  assert.equal(t.messages().length, 1);
  assert.equal(t.messages()[0].body.role, 'agent');
  assert.equal(t.el('reader-root').hidden, true);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /agent answer/);
  assert.match(t.el('reader-body').innerHTML, /載入全文中/);
  assert.equal(t.el('reader-copy').disabled, true);
  assert.equal(t.messages().length, 1, 'clicking must not duplicate the pending request');
  release();
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /complete reply/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /載入全文中/);
  assert.equal(t.el('reader-copy').disabled, false);
});

test('a completed reply prefetch displays synchronously and reopening reuses it', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  t.ui.context.openReaderFromSheet('agent', 0);
  t.ui.context.applyRoute();
  assert.match(t.el('reader-body').innerHTML, /FULL agent 0/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /載入/);
  t.browser.window.history.back();
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.messages().length, 1);
});

test('user messages prefill immediately but are fetched only on demand and then reused', async () => {
  let release;
  const t = readerSetup({ message: body => body.role === 'agent'
    ? jsonReply({ ok: true, text: 'agent full' })
    : new Promise(resolve => { release = () => resolve(jsonReply({ ok: true, text: 'user full' })); }) });
  await openSheetWithPreview(t);
  assert.equal(t.messages().length, 1);
  await t.tap('user', 1);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /second prompt/);
  assert.equal(t.messages().length, 2);
  release();
  await t.settle();
  t.browser.window.history.back();
  await t.settle();
  await t.tap('user', 1);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /user full/);
  assert.equal(t.messages().length, 2);
});

test('failed prefetches are silent and the reader fetches again when opened', async () => {
  let attempts = 0;
  const t = readerSetup({ message: () => ++attempts === 1
    ? Promise.reject(new Error('offline')) : jsonReply({ ok: true, text: 'recovered reply' }) });
  await openSheetWithPreview(t);
  assert.equal(t.el('sheet-status').textContent, '');
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /recovered reply/);
  assert.equal(attempts, 2);
});

test('partial prefetches are fetched again even when the preview revision stays the same', async () => {
  let attempts = 0;
  const t = readerSetup({ message: () => ++attempts === 1
    ? jsonReply({ ok: true, text: 'partial…', partial: true }) : jsonReply({ ok: true, text: 'now complete' }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /now complete/);
  assert.equal(attempts, 2);
});

test('refresh and reopen invalidate reply cache even if revision and clipped prefix stay the same', async () => {
  let attempts = 0;
  const t = readerSetup({ message: () => jsonReply({ ok: true, text: `reply ${++attempts}` }) });
  await openSheetWithPreview(t);
  t.ui.refreshPreview();
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /reply 2/);
  assert.equal(attempts, 2);
  t.ui.close();
  await t.settle();
  t.ui.open(t.current);
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /reply 3/);
});

test('newer fleet versions invalidate prefetched replies without replacing the frozen preview', async () => {
  let attempts = 0;
  const t = readerSetup({ message: () => ++attempts === 1 ? jsonReply({ ok: true, text: 'old full' })
    : jsonReply({ ok: false, error: 'content changed; refresh preview' }, 409) });
  t.current.revision = 3;
  await openSheetWithPreview(t);
  t.ui.render({ agents: [{ ...t.current, revision: 4 }] });
  assert.match(t.el('sheet-preview').innerHTML, /agent answer/);
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(attempts, 2);
  assert.match(t.el('reader-body').innerHTML, /已有新內容/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /old full/);
});

test('late prefetches from another pane cannot populate the active reader', async () => {
  let release;
  const t = readerSetup({ message: body => body.pane === '%1'
    ? new Promise(resolve => { release = () => resolve(jsonReply({ ok: true, text: 'WRONG PANE' })); })
    : jsonReply({ ok: true, text: 'correct pane' }) });
  await openSheetWithPreview(t);
  const other = { ...t.current, pane: '%2' };
  t.ui.render({ agents: [t.current, other] });
  t.ui.open(other);
  await t.settle();
  await t.tap('agent', 0);
  await t.settle();
  release();
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /correct pane/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /WRONG PANE/);
});

test('hidden sheets do not speculatively fetch full replies', async () => {
  const t = readerSetup();
  t.ui.visibility('hidden');
  await openSheetWithPreview(t);
  assert.equal(t.messages().length, 0);
});

function draftStorage() {
  const values = new Map();
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key) };
}

function typeDraft(t, text) {
  t.el('sheet-text').value = text;
  t.el('sheet-text').listeners.input();
}

test('text drafts survive sheet close and remain isolated by host, pane and PID', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  typeDraft(t, 'first session draft');
  t.ui.close();
  await t.settle();
  t.ui.open(t.current);
  assert.equal(t.el('sheet-text').value, 'first session draft');
  for (const other of [{ ...t.current, host: 'other' }, { ...t.current, pane: '%2' }, { ...t.current, pid: '999' }]) {
    t.ui.render({ agents: [t.current, other] });
    t.ui.open(other);
    await t.settle();
    assert.equal(t.el('sheet-text').value, '');
    typeDraft(t, `draft ${other.host} ${other.pane} ${other.pid}`);
    t.ui.open(t.current);
    await t.settle();
    assert.equal(t.el('sheet-text').value, 'first session draft');
    t.ui.open(other);
    await t.settle();
    assert.equal(t.el('sheet-text').value, `draft ${other.host} ${other.pane} ${other.pid}`);
    t.ui.open(t.current);
    await t.settle();
  }
});

test('reader text drafts survive a page reload and explicit clearing removes them', async () => {
  const localStorage = draftStorage();
  const first = readerSetup({ globals: { localStorage } });
  await openSheetWithPreview(first);
  await first.tap('agent', 0);
  await first.settle();
  typeDraft(first, 'unfinished reader reply\n第二行');
  const reloaded = readerSetup({ globals: { localStorage } });
  await openSheetWithPreview(reloaded);
  assert.equal(reloaded.el('sheet-text').value, 'unfinished reader reply\n第二行');
  typeDraft(reloaded, '');
  const cleared = readerSetup({ globals: { localStorage } });
  await openSheetWithPreview(cleared);
  assert.equal(cleared.el('sheet-text').value, '');
});

test('failed sends retain saved drafts and successful sends remove them across reloads', async () => {
  const localStorage = draftStorage();
  const first = readerSetup({ globals: { localStorage }, send: () => jsonReply({ ok: false, error: 'offline' }, 502) });
  await openSheetWithPreview(first);
  typeDraft(first, 'please keep this');
  await first.el('sheet-form').listeners.submit(submitEvent());
  first.ui.close();
  const reloaded = readerSetup({ globals: { localStorage } });
  await openSheetWithPreview(reloaded);
  assert.equal(reloaded.el('sheet-text').value, 'please keep this');
  await reloaded.el('sheet-form').listeners.submit(submitEvent());
  const sent = readerSetup({ globals: { localStorage } });
  await openSheetWithPreview(sent);
  assert.equal(sent.el('sheet-text').value, '');
});

test('a late send clears only its submitted draft after closing or switching sessions', async () => {
  for (const editWhilePending of [false, true]) {
    let release;
    const localStorage = draftStorage();
    const t = readerSetup({ globals: { localStorage }, send: () => new Promise(resolve => {
      release = () => resolve(jsonReply({ ok: true }));
    }) });
    await openSheetWithPreview(t);
    typeDraft(t, 'submitted text');
    const sending = t.el('sheet-form').listeners.submit(submitEvent());
    t.ui.close();
    await t.settle();
    if (editWhilePending) {
      t.ui.open(t.current);
      typeDraft(t, 'new unsent draft');
      t.ui.close();
    }
    const other = { ...t.current, pane: '%2' };
    t.ui.render({ agents: [t.current, other] });
    t.ui.open(other);
    await t.settle();
    typeDraft(t, 'other session draft');
    release();
    await sending;
    assert.equal(t.el('sheet-text').value, 'other session draft');
    t.ui.open(t.current);
    await t.settle();
    assert.equal(t.el('sheet-text').value, editWhilePending ? 'new unsent draft' : '');
  }
});

test('new text typed during a send is saved as the next draft', async () => {
  let release;
  const localStorage = draftStorage();
  const t = readerSetup({ globals: { localStorage }, send: () => new Promise(resolve => {
    release = () => resolve(jsonReply({ ok: true }));
  }) });
  await openSheetWithPreview(t);
  typeDraft(t, 'submitted text');
  const sending = t.el('sheet-form').listeners.submit(submitEvent());
  typeDraft(t, 'next reply');
  release();
  await sending;
  const reloaded = readerSetup({ globals: { localStorage } });
  await openSheetWithPreview(reloaded);
  assert.equal(reloaded.el('sheet-text').value, 'next reply');
});

test('drafts remain available when storage writes fail but reads still work', async () => {
  const t = readerSetup({ globals: { localStorage: {
    getItem: () => 'older stored draft', setItem: () => { throw new Error('quota'); }, removeItem: () => { throw new Error('quota'); },
  } } });
  await openSheetWithPreview(t);
  typeDraft(t, 'newer memory draft');
  t.ui.close();
  t.ui.open(t.current);
  await t.settle();
  assert.equal(t.el('sheet-text').value, 'newer memory draft');
  typeDraft(t, '');
  t.ui.close();
  t.ui.open(t.current);
  await t.settle();
  assert.equal(t.el('sheet-text').value, '');
});

test('reader output stays inert even if a peer relays hostile metadata', async () => {
  const t = readerSetup({ message: () => jsonReply({
    ok: true, role: 'agent', text: { length: '<img src=x onerror=alert(1)>' },
    chars: '<img src=x onerror=alert(2)>', truncated: true,
  }) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.doesNotMatch(t.el('reader-body').innerHTML, /<img/i);
  assert.doesNotMatch(t.el('reader-sub').textContent, /<img/i);
});

test('wide markdown in a preview scrolls in its own box instead of widening the message column', () => {
  // The vm harness has no layout engine, so guard the two CSS rules that make this work; see the browser check.
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /\.preview-line \{[^}]*grid-template-columns: 2\.4rem minmax\(0, 1fr\)/);
  assert.match(html, /\.preview-line \.text\.md table \{[^}]*display: block;[^}]*overflow-x: auto/);
});

test('a reader link to a host with an older tmux-attn explains what to do and offers no pointless retry', async () => {
  const t = readerSetup({ message: () => jsonReply({ ok: false, error: PEER_OUTDATED }, 502) });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.match(t.el('reader-body').innerHTML, /版本較舊/);
  assert.match(t.el('reader-body').innerHTML, /更新/);
  assert.doesNotMatch(t.el('reader-body').innerHTML, /data-retry|not found/);
  assert.equal(t.el('reader-copy').disabled, true);
});

test('attaching an image on a host with an older tmux-attn says so on the image', async () => {
  const t = uploader({ outdatedPeer: true });
  await t.pick([imageFile('a.jpg')]);
  assert.match(t.chips(), /attachment error/);
  assert.match(t.chips(), /版本較舊/);
  assert.doesNotMatch(t.chips(), /older tmux-attn/);
});

// ---- card layout --------------------------------------------------------

function cardHtmlFor(overrides) {
  const ui = dashboard(() => new Promise(() => {}));
  ui.render({ agents: [{ ...agent('', 'IDLE', true, true), project: 'demo', ...overrides }] });
  return ui.elements.get('list').innerHTML;
}

test('a card leads with the result and keeps only the latest prompt as context', () => {
  const html = cardHtmlFor({ preview: { users: ['prompt one', 'prompt two', 'prompt three'], agent: 'the finished result' } });
  const preview = html.slice(html.indexOf('<div class="preview">'));
  assert.ok(preview.indexOf('preview-line agent') < preview.indexOf('preview-line user'), 'result preview comes first');
  assert.ok(preview.indexOf('the finished result') < preview.indexOf('prompt three'), 'result comes before latest prompt within preview');
  assert.doesNotMatch(html, /prompt one|prompt two/);
  assert.equal((html.match(/class="preview-line (user|agent)"/g) || []).length, 2);
});

test('a card for a running agent shows its latest prompt when there is no result yet', () => {
  const html = cardHtmlFor({ state: 'RUNNING', pending: false, preview: { users: ['older', 'the latest ask'], agent: '' } });
  assert.match(html, /the latest ask/);
  assert.doesNotMatch(html, /older|preview-line agent/);
});

test('a card parked on background work is still a running card, marked with its own icon', () => {
  const parked = cardHtmlFor({ state: 'RUNNING', pending: false, background_wait: true, reason: '等待背景工作（1 shell）· 可先看進度' });
  assert.match(parked, /class="card running/);
  assert.match(parked, /<span class="status-mark"[^>]*><svg class="ico ico-hourglass"/);
  assert.match(parked, /class="reason"[^>]*>等待背景工作（1 shell）/);
  for (const overrides of [{ reason: '正在工作' }, { background_wait: false }, {}]) {
    const working = cardHtmlFor({ state: 'RUNNING', pending: false, ...overrides });
    assert.doesNotMatch(working, /class="emoji"/, 'ordinary running cards keep status in the rail/section only');
  }
});

test('the sheet keeps every prompt in order while cards are shortened', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  const html = t.el('sheet-preview').innerHTML;
  assert.ok(html.indexOf('first prompt') < html.indexOf('second prompt'));
  assert.ok(html.indexOf('second prompt') < html.indexOf('agent answer'));
});

test('a reason that only restates the state is left out, one that adds information stays', () => {
  const hidden = [
    ['IDLE', '已完成，尚未查看'], ['IDLE', '已完成，已查看'], ['IDLE', '閒置，等待新任務'], ['RUNNING', '正在工作'],
  ];
  for (const [state, reason] of hidden) {
    assert.doesNotMatch(cardHtmlFor({ state, reason }), /class="reason"/, reason);
  }
  const kept = ['發生錯誤，尚未查看', '已中斷，尚未查看', '已完成，尚未查看（背景工作仍在運行）', '需要批准指令或操作 · rm -rf build'];
  for (const reason of kept) {
    const html = cardHtmlFor({ state: reason.startsWith('需要') ? 'WAIT' : 'IDLE', reason });
    assert.match(html, /class="reason"/, reason);
  }
});

test('previews that overflow their lines are marked so they can fade out', () => {
  const ui = dashboard(() => new Promise(() => {}));
  const toggled = [];
  const preview = (name, scrollHeight, clientHeight) => ({
    scrollHeight, clientHeight, classList: { toggle: (cls, on) => toggled.push([name, cls, on]) },
  });
  ui.document.querySelectorAll = selector => (selector.includes('.preview-line') ? [preview('long', 130, 60), preview('short', 40, 40)] : []);
  ui.render({ agents: [{ ...agent('', 'IDLE', true, true), preview: { users: ['p'], agent: 'a' } }] });
  assert.deepEqual(toggled, [['long', 'clipped', true], ['short', 'clipped', false]]);
});

test('compact card previews cut on whole lines and keep full text available in the sheet', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.doesNotMatch(html, /max-height: 4\.9em|max-height: 6\.6em/);
  assert.match(html, /\.card \.preview-line \.text\.md \{[^}]*max-height: calc\(1\.45em \* 3\)/);
  assert.match(html, /\.card \.preview-line\.user \.text\.md \{[^}]*max-height: calc\(1\.45em \* 1\)/);
  assert.match(html, /\.card \.card-status:has\(\.reason\) ~ \.preview \.preview-line\.agent \.text\.md \{[^}]*max-height: calc\(1\.45em \* 1\)/);
  assert.match(html, /\.card \.preview-line \{[^}]*grid-template-columns: minmax\(0, 1fr\)/);
  assert.match(html, /\.card \.preview-line \.who \{[^}]*clip:/);
  assert.match(html, /\.text\.md\.clipped \{[^}]*mask-image/);
});

test('clipped previews are re-measured after web fonts load and when the window is resized', () => {
  const fontListeners = {};
  const browser = fakeBrowser();
  const ui = dashboard({
    window: browser.window,
    document: { fonts: { addEventListener: (type, fn) => { fontListeners[type] = fn; } } },
  });
  let overflow = false;
  ui.document.querySelectorAll = selector => (selector.includes('.preview-line')
    ? [{ scrollHeight: overflow ? 130 : 40, clientHeight: 60, classList: { toggle: (cls, on) => { toggled.push(on); } } }] : []);
  const toggled = [];
  ui.render({ agents: [{ ...agent('', 'IDLE', true, true), preview: { users: ['p'], agent: 'a' } }] });
  assert.deepEqual(toggled, [false]);
  overflow = true;                       // the web font arrives and the text now wraps onto more lines
  fontListeners.loadingdone();
  browser.listeners.resize();
  assert.deepEqual(toggled, [false, true, true]);
});

function killSetup({ kill, names = ['demo'] } = {}) {
  const calls = [];
  const clock = { now: 1_000_000 };
  const timers = [];
  const replaced = [];
  const refocused = [];
  const FakeDate = class extends Date { static now() { return clock.now; } };
  const doc = {
    // A card the page can swap in place: it records the new markup instead of touching a real DOM.
    querySelector(selector) {
      const key = (selector.match(/data-key="([^"]*)"/) || [])[1];
      if (key === undefined) return null;
      return {
        classList: { contains: () => false, add() {}, remove() {} },
        contains: node => node === ui.document.activeElement,
        set outerHTML(html) { replaced.push([key, html]); },
        querySelector: inner => ({ focus: () => refocused.push([key, inner]) }),
      };
    },
  };
  const ui = dashboard({
    document: doc,
    globals: { Date: FakeDate, setTimeout: (fn, ms) => { timers.push({ fn, at: clock.now + ms }); } },
    fetchRequest: async (url, options) => {
      calls.push({ url, body: JSON.parse(options.body) });
      if (url === '/api/kill') return kill ? kill() : jsonReply({ ok: true });
      if (url === '/api/preview') return jsonReply(PREVIEW);
      if (url === '/api/send' && send) return send(body);
      if (url === '/api/upload' && upload) return upload(body);
      return jsonReply({ ok: true });
    },
  });
  const agents = names.map((name, i) => ({ ...agent('lab', 'WAIT'), project: name, pane: `%${i + 1}`, pid: String(100 + i) }));
  ui.render({ agents });
  const keyOf = i => ui.context.agentKey(agents[i]);
  const tap = (i = 0, onKill = true) => ui.elements.get('list').listeners.click({
    target: { closest: selector => (selector === '[data-kill]' ? (onKill ? {} : null)
      : selector === '[data-later]' || selector === '[data-quick-reply]' || selector === '[data-shell-input]'
        ? null : { dataset: { key: keyOf(i) } }) },
  });
  const list = () => { ui.render({ agents }); return ui.elements.get('list').innerHTML; };
  const advance = ms => {
    clock.now += ms;
    const due = timers.filter(timer => timer.at <= clock.now);
    for (const timer of due) timers.splice(timers.indexOf(timer), 1);
    for (const timer of due) timer.fn();
  };
  const killCalls = () => calls.filter(call => call.url === '/api/kill');
  const live = () => ui.elements.get('kill-live').textContent;
  const lastHtml = i => (replaced.filter(([key]) => key === keyOf(i)).pop() || [])[1] || '';
  const focusTrash = () => { ui.document.activeElement = { closest: selector => (selector === '[data-kill]' ? {} : null) }; };
  return { ui, calls, replaced, refocused, agents, tap, list, advance, killCalls, live, lastHtml, focusTrash };
}

test('cards including untracked shells carry a trash button beside the age; the card itself is not a button', () => {
  const ui = dashboard();
  ui.render({ agents: [{ ...agent('lab', 'WAIT'), project: 'demo' },
    { ...agent('lab', 'SHELL', false), pane: '%9', pid: '9', project: 'plain-shell' }] });
  const list = ui.elements.get('list').innerHTML;
  assert.equal((list.match(/class="card-kill"/g) || []).length, 2);
  assert.match(list, /class="row1-side">\s*<div class="age">[^<]*<\/div>\s*<div class="card-actions"><button type="button" class="card-kill" data-kill aria-label="關閉 demo"/);
  assert.match(list, /data-key="lab\|%9\|9"[\s\S]*?<button type="button" class="card-kill" data-kill aria-label="關閉 plain-shell"/);
  assert.doesNotMatch(list, /card-kill-label/);
  // Nested interactive controls hide the trash from screen readers, so the open action is its own button.
  assert.doesNotMatch(list, /role="button"/);
  assert.equal((list.match(/class="card-open" aria-label="開啟 demo"/g) || []).length, 1);
});

test('untracked shell cards can be closed with two taps of the trash button', async () => {
  const t = killSetup();
  const shellAgent = { ...agent('lab', 'SHELL', false), pane: '%9', pid: '9', project: 'plain-shell' };
  t.agents[0] = shellAgent;
  t.ui.render({ agents: [shellAgent] });
  await t.tap(0);
  await settle();
  assert.equal(t.killCalls().length, 0);
  assert.match(t.lastHtml(0), /class="card-kill armed" data-kill aria-label="再按一次確認關閉 plain-shell"/);
  assert.equal(t.live(), '再按一次確認關閉 plain-shell');
  await t.tap(0);
  await settle();
  assert.deepEqual(t.killCalls().map(call => call.body), [{ host: 'lab', pane: '%9', pid: '9' }]);
});

test('the first tap arms the trash on that card only, announces it and never opens the sheet', async () => {
  const t = killSetup();
  await t.tap();
  await settle();
  assert.deepEqual(t.calls, []);
  assert.equal(t.replaced.length, 1);
  assert.match(t.lastHtml(0), /class="card-kill armed" data-kill aria-label="再按一次確認關閉 demo"/);
  assert.match(t.lastHtml(0), /class="card-kill-label">確認關閉/);
  assert.match(t.lastHtml(0), /class="card [^"]*\bkill-armed\b/);
  assert.equal(t.live(), '再按一次確認關閉 demo');
  assert.match(t.list(), /class="card-kill armed"/, 'a poll render keeps the arm');
});

test('arming one card disarms another, and a tap on the second card never closes it', async () => {
  const t = killSetup({ names: ['alpha', 'beta'] });
  await t.tap(0);
  await t.tap(1);
  await settle();
  assert.equal(t.killCalls().length, 0);
  assert.doesNotMatch(t.lastHtml(0), /armed/);
  assert.match(t.lastHtml(1), /card-kill armed/);
  await t.tap(1);
  await settle();
  assert.deepEqual(t.killCalls().map(call => call.body), [{ host: 'lab', pane: '%2', pid: '101' }]);
});

test('a second tap within five seconds closes the pane on its own host', async () => {
  const t = killSetup();
  await t.tap();
  await t.tap();
  await settle();
  assert.deepEqual(t.killCalls().map(call => call.body), [{ host: 'lab', pane: '%1', pid: '100' }]);
  assert.equal(t.calls.some(call => call.url === '/api/preview'), false);
});

test('the arm expires on a timer, and an older timer never cuts a newer arm short', async () => {
  const t = killSetup({ names: ['alpha', 'beta'] });
  await t.tap(0);
  t.advance(5000);
  assert.doesNotMatch(t.lastHtml(0), /armed/, 'the pill reverts by itself');
  assert.equal(t.killCalls().length, 0);
  await t.tap(0);
  t.advance(4000);
  await t.tap(1); // arms beta; alpha's timer is still pending
  t.advance(1000); // alpha's timer fires now
  assert.match(t.list(), /data-key="lab\|%2\|101"[^>]*>[\s\S]*?card-kill armed/, 'beta stays armed');
  t.advance(4100);
  assert.doesNotMatch(t.list(), /armed/);
});

test('a confirmed close stays on "closing" until a render no longer lists the pane', async () => {
  const t = killSetup();
  await t.tap();
  await t.tap();
  await settle();
  assert.match(t.lastHtml(0), /class="card-kill busy" data-kill[^>]*aria-disabled="true"/);
  assert.doesNotMatch(t.lastHtml(0), /\bdisabled\b(?!=)/);
  assert.match(t.list(), /card-kill busy/, 'a stale poll that still lists the pane keeps it busy');
  t.ui.render({ agents: [] });
  assert.doesNotMatch(t.list(), /busy/);
});

// The server rebuilds its snapshot in the background after a kill, so the first read afterwards can still list
// the pane. The page owes the user a quick re-read, not a wait for the next regular 20 s poll.
async function recheckSetup({ staysListed = false } = {}) {
  const timers = [];
  const row = { ...agent('lab', 'WAIT'), project: 'demo', pane: '%1', pid: '100' };
  let killed = false;
  let readsAfterKill = 0;
  const ui = dashboard({
    allowFleetFetch: true,
    globals: { setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout() {} },
    fetchRequest: async url => {
      if (url === '/api/kill') { killed = true; return response({ ok: true }); }
      if (url === '/api/fleet/plan') return response({ ok: true, hosts: [{ name: 'lab' }] });
      if (url.startsWith('/api/fleet/host')) {
        if (killed) readsAfterKill++;
        const stale = staysListed || !killed || readsAfterKill === 1;
        return response({ ok: true, hosts: [{ name: 'lab', ok: true }], agents: stale ? [row] : [] });
      }
      return response({ ok: true });
    },
  });
  const pump = async (rounds = 30) => {
    for (let i = 0; i < rounds; i++) {
      for (let j = 0; j < 6; j++) await settle();
      // Only timers a short re-read can use; the 5 s arm window and 35 s busy cap stay pending.
      const due = timers.filter(timer => timer.ms <= 3000);
      for (const timer of due) timers.splice(timers.indexOf(timer), 1);
      for (const timer of due) timer.fn();
    }
  };
  await pump(3);
  const tap = () => ui.elements.get('list').listeners.click({
    target: { closest: selector => (selector === '[data-kill]' ? {}
      : selector === '[data-later]' || selector === '[data-quick-reply]' || selector === '[data-shell-input]'
        ? null : { dataset: { key: ui.context.agentKey(row) } }) },
  });
  const reads = () => readsAfterKill;
  return { ui, tap, pump, reads };
}

test('a confirmed close re-reads shortly until the pane is gone instead of idling until the next poll', async () => {
  const t = await recheckSetup();
  assert.match(t.ui.elements.get('list').innerHTML, /demo/);
  await t.tap();
  await t.tap();
  await t.pump();
  assert.doesNotMatch(t.ui.elements.get('list').innerHTML, /card-kill busy/, 'the pane left the list within the short re-reads');
  assert.doesNotMatch(t.ui.elements.get('list').innerHTML, /demo/);
  assert.equal(t.reads(), 2, 'one stale read, then the fresh one, and no more once the pane is gone');
});

test('the short re-reads are bounded when the server keeps listing the pane', async () => {
  const t = await recheckSetup({ staysListed: true });
  await t.tap();
  await t.tap();
  await t.pump(60);
  assert.ok(t.reads() >= 2, 'it did try again');
  assert.ok(t.reads() <= 8, `bounded re-reads, got ${t.reads()}`);
  assert.match(t.ui.elements.get('list').innerHTML, /card-kill busy/, 'busy waits for the regular poll or the busy cap');
});

test('taps during an in-flight close are ignored', async () => {
  let release;
  const t = killSetup({ names: ['alpha', 'beta'], kill: () => new Promise(resolve => { release = () => resolve(jsonReply({ ok: true })); }) });
  await t.tap(0);
  const inFlight = t.tap(0); // the confirming tap waits on the request
  await settle();
  await t.tap(0);
  await t.tap(1);
  assert.equal(t.killCalls().length, 1);
  release();
  await inFlight;
});

test('a failed close shows and announces the reason, disarms, and the note clears itself', async () => {
  const t = killSetup({ kill: () => jsonReply({ ok: false, error: 'boom <b>' }, 409) });
  await t.tap();
  await t.tap();
  await settle();
  assert.match(t.lastHtml(0), /class="kill-note">boom &lt;b&gt;/);
  assert.doesNotMatch(t.lastHtml(0), /armed|busy/);
  assert.equal(t.live(), '關閉失敗：boom <b>');
  t.advance(6000);
  assert.doesNotMatch(t.lastHtml(0), /kill-note/);
  assert.doesNotMatch(t.list(), /kill-note/);
});

test('keyboard focus follows the trash when its markup is swapped, and only then', async () => {
  const t = killSetup();
  await t.tap();
  assert.deepEqual(t.refocused, []);
  t.focusTrash();
  await t.tap(); // confirm: the button re-renders as busy
  await settle();
  assert.ok(t.refocused.length >= 1);
  assert.ok(t.refocused.every(([key, selector]) => key === 'lab|%1|100' && selector === '[data-kill]'));
});

test('tapping the card body still opens the sheet', async () => {
  const t = killSetup();
  await t.tap(0, false);
  await settle();
  assert.equal(t.calls.some(call => call.url === '/api/preview'), true);
  assert.equal(t.killCalls().length, 0);
});

test('the reply sheet keeps its trash in the header, and attach and send inside one composer box', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const actions = html.slice(html.indexOf('<div class="sheet-actions">'), html.indexOf('id="sheet-close"'));
  assert.ok(actions.includes('id="sheet-kill"'), 'the trash sits beside later, refresh and close');
  assert.ok(actions.indexOf('id="sheet-later"') < actions.indexOf('id="sheet-kill"'));
  const form = html.slice(html.indexOf('<form class="sheet-compose"'), html.indexOf('</form>', html.indexOf('<form class="sheet-compose"')));
  const box = form.slice(form.indexOf('<div class="composer"'), form.indexOf('id="sheet-status"'));
  for (const id of ['sheet-attachments', 'sheet-text', 'sheet-attach', 'sheet-paste', 'sheet-send']) {
    assert.ok(box.includes(`id="${id}"`), `${id} belongs inside .composer`);
  }
  assert.ok(box.indexOf('id="sheet-attachments"') < box.indexOf('id="sheet-text"'), 'thumbnails sit above the text');
  assert.ok(box.indexOf('id="sheet-text"') < box.indexOf('id="sheet-attach"'), 'the toolbar sits below the text');
  assert.ok(box.indexOf('id="sheet-attach"') < box.indexOf('id="sheet-paste"'), 'paste sits beside attach');
  assert.ok(box.indexOf('id="sheet-paste"') < box.indexOf('id="sheet-send"'), 'send stays at the end of the bar');
  assert.ok(!box.includes('id="sheet-kill"'), 'the composer has no trash');
});

test('sheet trash closes the pane like the card: two taps, shared state, failures shown in the sheet', async () => {
  const calls = [];
  let fail = false;
  const ui = dashboard(async (url, options) => {
    calls.push(url);
    if (url === '/api/kill') return fail ? response({ ok: false, error: 'tmux gone' }, false) : response({ ok: true });
    return response({ ok: true, preview: { agent: 'result' }, revision: 2, viewable: true });
  });
  const current = { ...review('sheet', 2, 2), pane: '%7', pid: '77' };
  ui.render({ agents: [current] });
  ui.open(current);
  const button = ui.elements.get('sheet-kill');
  assert.equal(button.hidden, false);
  assert.match(button.innerHTML, /^<svg/);
  assert.equal(button.className, 'sheet-kill');
  button.listeners.click();
  assert.equal(calls.filter(url => url === '/api/kill').length, 0, 'the first tap only arms');
  assert.equal(button.className, 'sheet-kill armed');
  assert.match(button.innerHTML, /確認關閉/);
  ui.render({ agents: [current] });
  assert.match(ui.elements.get('list').innerHTML, /class="card-kill armed"/, 'the card behind shows the same arm');
  fail = true;
  button.listeners.click();
  await settle();
  assert.equal(calls.filter(url => url === '/api/kill').length, 1);
  assert.match(ui.elements.get('sheet-status').textContent, /關閉失敗：/);
  assert.equal(button.className, 'sheet-kill', 'a failed close returns to the idle trash');
});

test('sheet trash is hidden for a pane that cannot be closed', () => {
  const ui = dashboard();
  const current = { ...review('sheet', 2, 2), pane: '', pid: '' };
  ui.render({ agents: [current] });
  ui.open(current);
  assert.equal(ui.elements.get('sheet-kill').hidden, true);
});

const HUB = '5d18590aaaaa';
const hostRows = (...extra) => [{ name: 'hub', ok: true, source: 'local', version: HUB }, ...extra];

test('the update hint names peers on another version and offers the update action', () => {
  const ui = dashboard();
  ui.render({ version: HUB, agents: [], hosts: hostRows(
    { name: 'lab', ok: true, source: 'peer', url: 'http://lab', version: '8e7d0fcbbbbb' },
    { name: 'down', ok: false, source: 'peer', url: 'http://down' },
    { name: 'same', ok: true, source: 'peer', url: 'http://same', version: HUB },
  ) });
  const hint = ui.elements.get('update-hint');
  assert.equal(hint.hidden, false);
  assert.match(hint.innerHTML, /<strong>lab<\/strong>/);
  assert.match(hint.innerHTML, /8e7d0fc → hub 5d18590/);
  assert.match(hint.innerHTML, /data-update-all/);
  assert.doesNotMatch(hint.innerHTML, /down|same/, 'offline hosts and hosts already on the hub version stay out');
});

test('a peer that reports no version gets the bootstrap command, since it predates `tmux-attn update`', () => {
  const ui = dashboard();
  ui.render({ version: HUB, agents: [], hosts: hostRows({ name: 'old', ok: true, source: 'peer', url: 'http://old' }) });
  const html = ui.elements.get('update-hint').innerHTML;
  assert.match(html, /未回報版本 → hub 5d18590/);
  assert.match(html, /update\.sh \| TMUX_ATTN_REF=5d18590aaaaa sh/);
  assert.doesNotMatch(html, /tmux-attn update --ref/);
});

test('the update hint stays hidden when versions agree, the hub is unversioned, or only the hub is listed', () => {
  for (const [version, hosts] of [
    [HUB, hostRows({ name: 'lab', ok: true, source: 'peer', version: HUB })],
    ['', hostRows({ name: 'lab', ok: true, source: 'peer', version: 'ffffffffffff' })],
    [HUB, hostRows()],
  ]) {
    const ui = dashboard();
    ui.render({ version, agents: [], hosts });
    assert.equal(ui.elements.get('update-hint').hidden, true);
    assert.equal(ui.elements.get('update-hint').innerHTML, '');
  }
});

test('host names in the update hint are escaped', () => {
  const ui = dashboard();
  ui.render({ version: HUB, agents: [], hosts: hostRows({ name: '<img src=x onerror=1>', ok: true, source: 'peer', version: 'ffffffffffff' }) });
  assert.doesNotMatch(ui.elements.get('update-hint').innerHTML, /<img/);
});

test('the copy button puts the command on the clipboard, falling back when there is no clipboard API', async () => {
  const written = [];
  const ui = dashboard({ navigator: { clipboard: { writeText: async text => { written.push(text); } } } });
  const button = { dataset: { copy: 'tmux-attn update' }, textContent: '複製' };
  const click = target => ui.elements.get('update-hint').listeners.click({ target: { closest: s => (s === '[data-copy]' ? target : null) } });
  await click(button);
  assert.deepEqual(written, ['tmux-attn update']);
  assert.equal(button.textContent, '已複製');
  await click(null);
  assert.equal(written.length, 1, 'a click elsewhere in the hint does nothing');
  const plain = { dataset: { copy: 'x' }, textContent: '複製' };
  await dashboard().elements.get('update-hint').listeners.click({ target: { closest: s => (s === '[data-copy]' ? plain : null) } });
  assert.equal(plain.textContent, '無法複製');
});

test('identical update-hint markup is not rewritten on every poll, so a selection or the copied label survives', () => {
  const ui = dashboard();
  const payload = { version: HUB, agents: [], hosts: hostRows({ name: 'lab', ok: true, source: 'peer', version: 'ffffffffffff' }) };
  ui.render(payload);
  const hint = ui.elements.get('update-hint');
  hint.innerHTML = 'user-visible state';
  ui.render(payload);
  assert.equal(hint.innerHTML, 'user-visible state');
  ui.render({ ...payload, hosts: hostRows({ name: 'lab', ok: true, source: 'peer', version: HUB }) });
  assert.equal(hint.innerHTML, '');
});

function updatingDashboard(fetchRequest, globals = {}) {
  const ui = dashboard({ allowFleetFetch: true, fetchRequest, globals });
  ui.render({ version: HUB, agents: [], hosts: hostRows(
    { name: 'lab', ok: true, source: 'peer', version: 'a'.repeat(12) },
  ) });
  return ui;
}
const jsonResponse = data => ({ ok: true, json: async () => data });
const updateClick = (ui, selector) => ui.elements.get('update-hint').listeners.click({
  target: { closest: s => s === selector ? {} : null },
});

test('updates remain busy through restart and preserve success until dismissed', async () => {
  let state = 'running';
  const ui = updatingDashboard(async url => url === '/api/fleet/update'
    ? jsonResponse({ ok: true, ref: 'c'.repeat(40), hosts: [{ name: 'lab', ok: true, started: true }] })
    : url.startsWith('/api/fleet/update-status')
      ? jsonResponse({ ok: true, hosts: [{ name: 'lab', state }] }) : new Promise(() => {}));
  await ui.context.runFleetUpdate();
  const hint = ui.elements.get('update-hint');
  assert.match(hint.innerHTML, /更新中/);
  assert.match(hint.innerHTML, /disabled/);
  assert.equal(hint.attrs['aria-busy'], 'true');
  ui.render({ version: HUB, agents: [], hosts: hostRows({ name: 'lab', pending: true, source: 'peer' }) });
  assert.equal(hint.hidden, false);
  assert.match(hint.innerHTML, /lab/);
  state = 'success';
  await ui.context.pollUpdateRun();
  ui.render({ version: HUB, agents: [], hosts: hostRows({ name: 'lab', ok: true, source: 'peer', version: HUB }) });
  assert.match(hint.innerHTML, /全部客戶端更新成功/);
  assert.match(hint.innerHTML, /data-update-dismiss/);
  assert.doesNotMatch(hint.innerHTML, /data-update-retry/);
  assert.equal(hint.attrs['aria-busy'], 'false');
  await updateClick(ui, '[data-update-dismiss]');
  assert.equal(hint.hidden, true);
});

test('failed updates offer retry and retry waits for confirmation again', async () => {
  let state = 'failed';
  let posts = 0;
  const ui = updatingDashboard(async url => {
    if (url === '/api/fleet/update') {
      posts++;
      return jsonResponse({ ok: true, ref: 'c'.repeat(40), hosts: [{ name: 'lab', ok: true, started: true }] });
    }
    if (url.startsWith('/api/fleet/update-status')) return jsonResponse({ ok: true, hosts: [{ name: 'lab', state, error: 'rollback' }] });
    return new Promise(() => {});
  });
  await ui.context.runFleetUpdate();
  assert.match(ui.elements.get('update-hint').innerHTML, /rollback/);
  assert.match(ui.elements.get('update-hint').innerHTML, /data-update-retry/);
  state = 'success';
  await updateClick(ui, '[data-update-retry]');
  assert.equal(posts, 2);
  assert.match(ui.elements.get('update-hint').innerHTML, /全部客戶端更新成功/);
});

test('unreachable status polling times out with a retry action', async () => {
  let now = 0;
  const ui = updatingDashboard(async url => {
    if (url === '/api/fleet/update') return jsonResponse({ ok: true, ref: 'c'.repeat(40), hosts: [{ name: 'lab', ok: true, running: true }] });
    if (url.startsWith('/api/fleet/update-status')) throw new Error('offline');
    return new Promise(() => {});
  }, { Date: { now: () => now } });
  await ui.context.runFleetUpdate();
  assert.match(ui.elements.get('update-hint').innerHTML, /更新中/);
  now = 240001;
  await ui.context.pollUpdateRun();
  assert.match(ui.elements.get('update-hint').innerHTML, /逾時/);
  assert.match(ui.elements.get('update-hint').innerHTML, /data-update-retry/);
});

test('a lost start response keeps polling because clients may already be updating', async () => {
  let state = 'running';
  const ui = updatingDashboard(async url => {
    if (url === '/api/fleet/update') throw new Error('connection reset');
    if (url.startsWith('/api/fleet/update-status')) return jsonResponse({ ok: true, ref: 'c'.repeat(40), hosts: [{ name: 'lab', state }] });
    return new Promise(() => {});
  });
  await ui.context.runFleetUpdate();
  assert.match(ui.elements.get('update-hint').innerHTML, /更新中/);
  assert.doesNotMatch(ui.elements.get('update-hint').innerHTML, /data-update-retry/);
  state = 'success';
  await ui.context.pollUpdateRun();
  assert.match(ui.elements.get('update-hint').innerHTML, /更新成功/);
});

test('dismiss after success does not resurrect the stale fleet snapshot', async () => {
  const ui = updatingDashboard(async url => {
    if (url === '/api/fleet/update') return jsonResponse({ ok: true, ref: HUB.padEnd(40, 'a'), hosts: [{ name: 'lab', ok: true, started: true }] });
    if (url.startsWith('/api/fleet/update-status')) return jsonResponse({ ok: true, hosts: [{ name: 'lab', state: 'success' }] });
    return new Promise(() => {});
  });
  await ui.context.runFleetUpdate();
  assert.match(ui.elements.get('update-hint').innerHTML, /更新成功/);
  await updateClick(ui, '[data-update-dismiss]');
  assert.equal(ui.elements.get('update-hint').hidden, true);
});

test('a hub version that is not a commit hash never produces a command', () => {
  const ui = dashboard();
  ui.render({ version: 'abc; rm -rf ~', agents: [], hosts: hostRows({ name: 'lab', ok: true, source: 'peer', version: 'ffffffffffff' }) });
  assert.equal(ui.elements.get('update-hint').hidden, true);
});


// ---- sheet redesign

function sheetAgent(extra = {}) {
  return { ...agent('lab', 'IDLE'), project: 'demo', cli: 'claude', branch: 'main', dirty: true, path: '/work/demo',
    age: '2m', reason: '已完成，尚未查看', ...extra };
}

test('the sheet header carries the CLI badge and keeps branch, dirty flag and age in one meta row', () => {
  const ui = dashboard();
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  assert.match(ui.elements.get('sheet-cli').innerHTML, /class="cli claude"/);
  const env = ui.elements.get('sheet-env');
  assert.equal(env.hidden, false);
  assert.match(env.innerHTML, /class="branch">main</);
  assert.match(env.innerHTML, /class="dirty">dirty</);
  assert.match(env.innerHTML, />2m</);
  assert.doesNotMatch(env.innerHTML, /\/work\/demo/, 'the path stays out of the way until asked for');
  assert.equal(ui.elements.get('sheet-path').textContent, '/work/demo');
  assert.equal(ui.elements.get('sheet-path').hidden, true);
});

test('the path toggle shows and hides the path, and a new session starts collapsed', () => {
  const ui = dashboard();
  const a = sheetAgent();
  const b = sheetAgent({ pane: '%2', pid: '2', project: 'other', path: '/work/other' });
  ui.render({ agents: [a, b] });
  ui.open(a);
  const attrs = {};
  const button = { setAttribute: (k, v) => { attrs[k] = v; } };
  const tap = () => ui.elements.get('sheet-env').listeners.click({ target: { closest: s => (s === '[data-toggle-path]' ? button : null) } });
  tap();
  assert.equal(ui.elements.get('sheet-path').hidden, false);
  assert.equal(attrs['aria-expanded'], 'true');
  tap();
  assert.equal(ui.elements.get('sheet-path').hidden, true);
  tap();
  ui.close();
  ui.open(b);
  assert.equal(ui.elements.get('sheet-path').hidden, true);
  assert.equal(ui.elements.get('sheet-path').textContent, '/work/other');
});

const FULL = { ok: true, revision: 3, viewable: false,
  preview: { users: ['first ask', 'second ask', 'latest ask'], agent: 'the result' } };

async function sheetWith(preview = FULL) {
  const ui = dashboard(async url => response(url === '/api/preview' ? preview : { ok: true }));
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  await settle();
  return { ui, html: () => ui.elements.get('sheet-preview').innerHTML };
}

test('older prompts fold into one line, the latest prompt and the result stay in order, indices are kept', async () => {
  const { html } = await sheetWith();
  const h = html();
  assert.match(h, /data-earlier[^>]*aria-expanded="false">較早的 2 則訊息</);
  assert.match(h, /class="earlier" hidden>[\s\S]*data-index="0"[\s\S]*data-index="1"[\s\S]*<\/div>/);
  assert.ok(h.indexOf('data-index="1"') < h.indexOf('latest ask'), 'earlier ones come first');
  assert.ok(h.indexOf('latest ask') < h.indexOf('the result'), 'the result stays after the prompt it answers');
  assert.match(h, /data-role="user" data-index="2"/);
  assert.match(h, /data-role="agent" data-index="0"/);
  assert.doesNotMatch(h.slice(0, h.indexOf('class="earlier"')), /first ask/);
});

test('a single prompt has no fold; expanding the fold works in place, survives a refresh, and resets for the next session', async () => {
  const one = await sheetWith({ ok: true, revision: 1, viewable: false, preview: { users: ['only'], agent: 'r' } });
  assert.doesNotMatch(one.html(), /earlier/);
  const { ui, html } = await sheetWith();
  const attrs = {};
  const panel = { hidden: true };
  const toggle = { setAttribute: (k, v) => { attrs[k] = v; }, nextElementSibling: panel };
  const tapFold = () => ui.elements.get('sheet-preview').listeners.click({
    target: { closest: s => (s === '[data-earlier]' ? toggle : null) } });
  const before = html();
  await tapFold();
  assert.equal(html(), before, 'no re-render: replacing the button would drop keyboard focus');
  assert.equal(attrs['aria-expanded'], 'true');
  assert.equal(panel.hidden, false);
  ui.refreshPreview();
  await settle();
  assert.doesNotMatch(html(), /class="earlier" hidden/, 'a refresh must not re-collapse what the user opened');
  await tapFold();
  assert.equal(panel.hidden, true);
  await tapFold();
  ui.close();
  const other = sheetAgent({ pane: '%2', pid: '2', project: 'other' });
  ui.render({ agents: [sheetAgent(), other] });
  ui.open(other);
  await settle();
  assert.match(html(), /class="earlier" hidden/, 'a different session starts folded');
});

test('the refresh control is an icon whose label only shows when something newer exists', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /<button[^>]*id="sheet-refresh"[^>]*>[\s\S]*?<span class="refresh-label sr-only" id="sheet-refresh-label">重新整理內容<\/span>/);
  assert.doesNotMatch(html, /class="host-pill" id="sheet-refresh"/);
});

test('the loading bar shows while the full preview loads and is gone afterwards, even on failure', async () => {
  for (const fail of [false, true]) {
    const ui = dashboard(async url => { if (fail && url === '/api/preview') throw new Error('offline'); return response(url === '/api/preview' ? FULL : { ok: true }); });
    const a = sheetAgent();
    ui.render({ agents: [a] });
    ui.open(a);
    assert.equal(ui.elements.get('sheet-progress').hidden, false);
    await settle();
    assert.equal(ui.elements.get('sheet-progress').hidden, true);
  }
});

test('while the sheet is open the page behind it is inert, and it is released on close', () => {
  const wrap = { inert: false };
  const ui = dashboard({ document: { querySelector: s => (s === '.wrap' ? wrap : null) } });
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  assert.equal(wrap.inert, true);
  ui.close();
  assert.equal(wrap.inert, false);
});

test('desktop detail switches cards in place, syncs both drafts and becomes modal at phone width', async () => {
  const browser = fakeBrowser();
  const wrap = { inert: false };
  const timers = new Map();
  const saves = [];
  let desktop = true;
  let timerId = 0;
  const ui = dashboard({
    window: { ...browser.window, matchMedia: query => ({ matches: desktop && query === '(min-width: 1200px)' }) },
    document: { querySelector: selector => selector === '.wrap' ? wrap : null },
    globals: {
      setTimeout(fn, delay) {
        const id = ++timerId;
        if (delay === 450) timers.set(id, fn);
        return id;
      },
      clearTimeout: id => timers.delete(id),
    },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return jsonReply(PREVIEW);
      if (url === '/api/draft' && options.method === 'POST') {
        const draft = JSON.parse(options.body);
        saves.push(draft);
        return jsonReply({ ok: true, draft });
      }
      return jsonReply({ ok: true });
    },
  });
  const first = sheetAgent({ project: 'first' });
  const second = sheetAgent({ project: 'second', pane: '%2' });
  const panel = ui.elements.get('sheet-panel');
  const text = ui.elements.get('sheet-text');
  ui.render({ agents: [first, second] });
  await ui.open(first);
  assert.equal(panel.attrs['aria-modal'], 'false');
  assert.equal(wrap.inert, false);
  text.value = 'first draft';
  text.listeners.input();
  await ui.open(second);
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  assert.equal(ui.elements.get('sheet-title').textContent, 'second');
  assert.equal(text.value, '');
  text.value = 'second draft';
  text.listeners.input();
  assert.equal(timers.size, 2);
  await Promise.all([...timers.values()].map(fn => fn()));
  assert.deepEqual(saves.map(draft => [draft.pane, draft.text]), [['%1', 'first draft'], ['%2', 'second draft']]);
  await ui.open(first);
  assert.equal(text.value, 'first draft');
  assert.equal(browser.window.history.length, 2);
  desktop = false;
  browser.listeners.resize();
  assert.equal(panel.attrs['aria-modal'], 'true');
  assert.equal(wrap.inert, true);
  desktop = true;
  browser.listeners.resize();
  assert.equal(panel.attrs['aria-modal'], 'false');
  assert.equal(wrap.inert, false);
  assert.equal(text.value, 'first draft');
  browser.window.history.back();
  await flush();
  assert.equal(ui.elements.get('sheet-root').hidden, true);
});

test('the keyboard shrinks sheet and reader roots to the visible area and compacts the header', () => {
  assert.deepEqual(JSON.parse(JSON.stringify(dashboard().context.viewportMetrics({ height: 430, offsetTop: 0 }, 844))),
    { height: 430, top: 0, keyboard: true });
  assert.equal(dashboard().context.viewportMetrics({ height: 820, offsetTop: 0 }, 844).keyboard, false, 'browser chrome is not a keyboard');
  const calls = {};
  const classes = {};
  const readerCalls = {};
  const listeners = {};
  const ui = dashboard({ window: { visualViewport: { height: 844, offsetTop: 0, addEventListener: (t, fn) => { listeners[t] = fn; } }, innerHeight: 844 } });
  const root = ui.elements.get('sheet-root');
  root.style = { setProperty: (k, v) => { calls[k] = v; } };
  ui.elements.get('reader-root').style = { setProperty: (k, v) => { readerCalls[k] = v; } };
  root.classList = { add() {}, remove() {}, toggle: (c, on) => { classes[c] = on; } };
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  ui.context.window.visualViewport.height = 430;
  listeners.resize();
  assert.equal(calls['--vv-h'], '430px');
  assert.equal(readerCalls['--vv-h'], '430px');
  assert.equal(readerCalls['--vv-top'], '0px');
  assert.equal(classes['kb-open'], true);
  ui.context.window.visualViewport.height = 844;
  listeners.resize();
  assert.equal(classes['kb-open'], false);
});

test('dragging the header down dismisses the sheet; a short drag springs back', () => {
  const { dragOutcome } = dashboard().context;
  assert.equal(dragOutcome(120, 600), 'dismiss');
  assert.equal(dragOutcome(60, 80), 'dismiss', 'a quick flick');
  assert.equal(dragOutcome(60, 900), 'back');
  assert.equal(dragOutcome(-50, 100), 'back');
  const ui = dashboard();
  const style = {};
  const panel = ui.elements.get('sheet-panel');
  panel.style = style;
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  const drag = ui.elements.get('sheet-drag');
  const at = (y, extra = {}) => ({ clientY: y, pointerId: 1, target: { closest: () => null }, currentTarget: { setPointerCapture() {} }, ...extra });
  drag.listeners.pointerdown(at(100));
  ui.setNow(100); drag.listeners.pointermove(at(150));
  assert.equal(style.transform, 'translateY(50px)');
  ui.setNow(900); drag.listeners.pointerup(at(150));
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  assert.equal(style.transform, '');
  drag.listeners.pointerdown(at(100));
  ui.setNow(1000); drag.listeners.pointermove(at(260));
  ui.setNow(1100); drag.listeners.pointerup(at(260));
  assert.equal(ui.elements.get('sheet-root').hidden, true);
});

test('a drag that starts on a button is left to the button', () => {
  const ui = dashboard();
  ui.elements.get('sheet-panel').style = {};
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  const drag = ui.elements.get('sheet-drag');
  drag.listeners.pointerdown({ clientY: 0, pointerId: 1, target: { closest: s => (s === 'button' ? {} : null) }, currentTarget: { setPointerCapture() {} } });
  drag.listeners.pointermove({ clientY: 300, pointerId: 1 });
  drag.listeners.pointerup({ clientY: 300, pointerId: 1 });
  assert.equal(ui.elements.get('sheet-root').hidden, false);
});

test('after a send the card says so until the agent shows as running or eight seconds pass', async () => {
  const clock = { now: 5_000_000 };
  const FakeDate = class extends Date { static now() { return clock.now; } };
  const ui = dashboard({ globals: { Date: FakeDate }, fetchRequest: async url => response(url === '/api/preview' ? FULL : { ok: true }) });
  const a = sheetAgent({ state: 'WAIT', pending: true, category: 'wait' });
  ui.render({ agents: [a] });
  ui.open(a);
  await settle();
  ui.elements.get('sheet-text').value = 'go ahead';
  await ui.elements.get('sheet-form').listeners.submit({ preventDefault() {} });
  const list = () => { ui.render({ agents: [a] }); return ui.elements.get('list').innerHTML; };
  assert.match(list(), /class="sent-tag">已送出/);
  assert.doesNotMatch((ui.render({ agents: [{ ...a, state: 'RUNNING', category: 'running', pending: false }] }), ui.elements.get('list').innerHTML), /sent-tag/);
  clock.now += 9000;
  assert.doesNotMatch(list(), /sent-tag/);
});


// ---- review hardening

function stubSheetChrome(ui) {
  const log = { props: {}, removed: [], classes: {}, transform: [] };
  const root = ui.elements.get('sheet-root');
  root.style = { setProperty: (k, v) => { log.props[k] = v; }, removeProperty: k => { log.removed.push(k); } };
  root.classList = { add: c => { log.classes[c] = true; }, remove: c => { log.classes[c] = false; }, toggle: (c, on) => { log.classes[c] = on; } };
  const panel = ui.elements.get('sheet-panel');
  panel.style = { set transform(v) { log.transform.push(v); }, get transform() { return log.transform.at(-1); } };
  return log;
}

test('closing the sheet clears everything it set: viewport vars, keyboard class, drag offset, loading bar, inert', () => {
  const wrap = { inert: false };
  const vv = { height: 430, offsetTop: 12, scale: 1, addEventListener() {} };
  const ui = dashboard({ window: { visualViewport: vv, innerHeight: 844 }, document: { querySelector: s => (s === '.wrap' ? wrap : null) } });
  const log = stubSheetChrome(ui);
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  assert.deepEqual([log.props['--vv-h'], log.props['--vv-top'], log.classes['kb-open']], ['430px', '12px', true],
    'the viewport is applied on open, without waiting for an event');
  ui.close();
  assert.deepEqual(log.removed.sort(), ['--vv-h', '--vv-top']);
  assert.equal(log.classes['kb-open'], false);
  assert.equal(log.transform.at(-1), '');
  assert.equal(ui.elements.get('sheet-progress').hidden, true);
  assert.equal(wrap.inert, false);
});

test('visualViewport scroll as well as resize re-applies the viewport, and the top offset is used', () => {
  const listeners = {};
  const vv = { height: 500, offsetTop: 0, scale: 1, addEventListener: (t, fn) => { listeners[t] = fn; } };
  const ui = dashboard({ window: { visualViewport: vv, innerHeight: 500 } });
  const log = stubSheetChrome(ui);
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  vv.offsetTop = 40;
  listeners.scroll();
  assert.equal(log.props['--vv-top'], '40px');
  assert.equal(typeof listeners.resize, 'function');
});

test('a pinch-zoomed page is not mistaken for a keyboard', () => {
  const { viewportMetrics } = dashboard().context;
  assert.equal(viewportMetrics({ height: 430, offsetTop: 0, scale: 1 }, 844).keyboard, true);
  assert.equal(viewportMetrics({ height: 430, offsetTop: 0, scale: 2 }, 844).keyboard, false);
});

test('drag handling ignores the mouse, a second finger and anything after the pointer is lost', () => {
  const ui = dashboard();
  const log = stubSheetChrome(ui);
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  const drag = ui.elements.get('sheet-drag');
  const ev = (y, extra = {}) => ({ clientY: y, pointerId: 1, pointerType: 'touch', isPrimary: true,
    target: { closest: () => null }, currentTarget: { setPointerCapture() {} }, ...extra });
  drag.listeners.pointerdown(ev(0, { pointerType: 'mouse' }));
  drag.listeners.pointermove(ev(300, { pointerType: 'mouse' }));
  drag.listeners.pointerup(ev(300, { pointerType: 'mouse' }));
  assert.equal(ui.elements.get('sheet-root').hidden, false, 'a mouse selection must not dismiss');
  drag.listeners.pointerdown(ev(0, { isPrimary: false }));
  drag.listeners.pointerup(ev(300));
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  drag.listeners.pointerdown(ev(0));
  drag.listeners.pointermove(ev(50, { pointerId: 2 }));
  assert.equal(log.transform.includes('translateY(50px)'), false, 'another pointer cannot move the sheet');
  drag.listeners.pointerup(ev(300, { pointerId: 2 }));
  assert.equal(ui.elements.get('sheet-root').hidden, false, 'another pointer cannot move or finish this drag');
  drag.listeners.pointermove(ev(50));
  drag.listeners.pointercancel(ev(50, { pointerId: 2 }));
  drag.listeners.lostpointercapture(ev(50, { target: drag, pointerId: 2 }));
  assert.equal(log.transform.at(-1), 'translateY(50px)', 'another pointer cannot cancel this drag');
  drag.listeners.lostpointercapture(ev(50, { target: drag }));
  drag.listeners.pointermove(ev(300));
  assert.equal(log.transform.at(-1), '', 'after the capture is lost nothing follows the pointer');
  drag.listeners.pointerdown(ev(0));
  drag.listeners.pointercancel(ev(0));
  drag.listeners.pointerup(ev(300));
  assert.equal(ui.elements.get('sheet-root').hidden, false);
});

test('the pointer is captured so a drag keeps following the finger outside the header', () => {
  const ui = dashboard();
  stubSheetChrome(ui);
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  let captured = 0;
  ui.elements.get('sheet-drag').listeners.pointerdown({ clientY: 0, pointerId: 1, pointerType: 'touch', isPrimary: true,
    target: { closest: () => null }, currentTarget: { setPointerCapture: () => { captured += 1; } } });
  assert.equal(captured, 1);
});

test('browser back closes the open sheet via the history entry it pushed', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  assert.equal(t.browser.state.stack.length, 2, 'opening the sheet pushes a history entry');
  assert.equal(t.browser.state.hist[1] && t.browser.state.hist[1].attnSheet, 1);
  assert.equal(t.el('sheet-root').hidden, false);
  t.browser.window.history.back();
  await t.settle();
  assert.equal(t.el('sheet-root').hidden, true);
  assert.equal(t.browser.state.stack.length, 1);
});

test('swiping the sheet right from the left edge closes it and ignores the mouse', () => {
  const { swipeOutcome, sheetSwipeOrigin } = dashboard().context;
  assert.equal(swipeOutcome(120, 600), 'dismiss');
  assert.equal(sheetSwipeOrigin({ target: { closest: s => (s.includes('sheet-edge-swipe') ? {} : null) } }), true);
  assert.equal(sheetSwipeOrigin({ target: { closest: s => (s === 'button' ? {} : null) } }), false);

  const ui = dashboard();
  const style = {};
  const classes = new Set();
  const panel = ui.elements.get('sheet-panel');
  panel.style = style;
  panel.classList = { add: c => classes.add(c), remove: c => classes.delete(c), toggle() {} };
  let captured = 0;
  let released = 0;
  panel.setPointerCapture = () => { captured += 1; };
  panel.releasePointerCapture = () => { released += 1; };
  const a = sheetAgent();
  ui.render({ agents: [a] });
  ui.open(a);
  assert.equal(ui.elements.get('sheet-root').hidden, false);

  const edge = ui.elements.get('sheet-edge-swipe');
  const at = (x, y, extra = {}) => ({
    clientX: x, clientY: y, pointerId: 1, pointerType: 'touch', isPrimary: true,
    cancelable: true, preventDefault() {},
    target: { closest: s => (String(s).includes('sheet-edge-swipe') ? edge : null) },
    currentTarget: edge,
    ...extra,
  });
  edge.listeners.pointerdown(at(8, 120));
  ui.setNow(100); panel.listeners.pointermove(at(16, 122));
  assert.equal(style.transform || undefined, undefined, 'no transform before horizontal lock');
  panel.listeners.pointermove(at(80, 124));
  assert.equal(style.transform, 'translateX(72px)');
  assert.equal(classes.has('dragging'), true);
  assert.equal(captured, 1);
  ui.setNow(900); panel.listeners.pointerup(at(80, 124));
  assert.equal(ui.elements.get('sheet-root').hidden, false, 'a short drag springs back');
  assert.equal(style.transform, '');
  assert.equal(released, 1);

  edge.listeners.pointerdown(at(8, 120));
  ui.setNow(1000); panel.listeners.pointermove(at(40, 120));
  panel.listeners.lostpointercapture(at(40, 120, { target: edge, currentTarget: panel }));
  panel.listeners.lostpointercapture(at(40, 120, { target: panel, currentTarget: panel, pointerId: 2 }));
  panel.listeners.pointercancel(at(40, 120, { pointerId: 2 }));
  assert.equal(style.transform, 'translateX(32px)', 'the swipe survives transferring capture or another pointer ending');
  panel.listeners.pointermove(at(180, 128));
  assert.equal(style.transform, 'translateX(172px)');
  ui.setNow(1100); panel.listeners.pointerup(at(180, 128));
  assert.equal(ui.elements.get('sheet-root').hidden, true);

  ui.open(a);
  edge.listeners.pointerdown(at(8, 120));
  panel.listeners.pointermove(at(180, 128));
  panel.listeners.lostpointercapture(at(180, 128, { target: panel, currentTarget: panel }));
  panel.listeners.pointerup(at(180, 128));
  assert.equal(style.transform, '', 'the swipe resets when the panel loses capture');
  assert.equal(ui.elements.get('sheet-root').hidden, false);

  edge.listeners.pointerdown(at(8, 120, { pointerType: 'mouse' }));
  panel.listeners.pointermove(at(200, 120, { pointerType: 'mouse' }));
  panel.listeners.pointerup(at(200, 120, { pointerType: 'mouse' }));
  assert.equal(ui.elements.get('sheet-root').hidden, false, 'mouse must not dismiss');
});

test('swiping the reader right from the header or left edge closes it', async () => {
  const { swipeOutcome, readerSwipeOrigin } = dashboard().context;
  assert.equal(swipeOutcome(120, 600), 'dismiss');
  assert.equal(swipeOutcome(60, 80), 'dismiss', 'a quick flick');
  assert.equal(swipeOutcome(60, 900), 'back');
  assert.equal(swipeOutcome(-50, 100), 'back');
  assert.equal(readerSwipeOrigin({
    clientX: 120, target: { closest: s => (s === '.reader-top' ? {} : null) },
  }, { getBoundingClientRect: () => ({ left: 0 }) }), 'top');
  assert.equal(readerSwipeOrigin({
    clientX: 12, target: { closest: () => null },
  }, { getBoundingClientRect: () => ({ left: 0 }) }), 'edge');
  assert.equal(readerSwipeOrigin({
    clientX: 120, target: { closest: s => (s === 'button' ? {} : null) },
  }, { getBoundingClientRect: () => ({ left: 0 }) }), '');
  assert.equal(readerSwipeOrigin({
    clientX: 18, target: { closest: s => (s.includes('pre') ? {} : null) },
  }, { getBoundingClientRect: () => ({ left: 0 }) }), '', 'code stays horizontally scrollable at the left edge');

  const t = readerSetup();
  const style = {};
  const classes = new Set();
  const root = t.el('reader-root');
  root.style = style;
  root.classList = { add: c => classes.add(c), remove: c => classes.delete(c), toggle() {} };
  root.getBoundingClientRect = () => ({ left: 0 });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(root.hidden, false);

  let captured = 0;
  let released = 0;
  root.setPointerCapture = () => { captured += 1; };
  root.releasePointerCapture = () => { released += 1; };
  const at = (x, y, extra = {}) => ({
    clientX: x, clientY: y, pointerId: 1, pointerType: 'touch', isPrimary: true,
    target: { closest: s => (s === '.reader-top' ? {} : null) },
    currentTarget: root,
    ...extra,
  });
  root.listeners.pointerdown(at(40, 20));
  t.ui.setNow(100); root.listeners.pointermove(at(48, 22));
  assert.equal(style.transform || undefined, undefined, 'no transform before horizontal lock');
  assert.equal(captured, 0);
  root.listeners.pointermove(at(90, 24));
  assert.equal(style.transform, 'translateX(50px)');
  assert.equal(classes.has('dragging'), true);
  assert.equal(captured, 1);
  t.ui.setNow(900); root.listeners.pointerup(at(90, 24));
  assert.equal(root.hidden, false, 'a short drag springs back');
  assert.equal(style.transform, '');
  assert.equal(released, 1);

  root.listeners.pointerdown(at(40, 20));
  t.ui.setNow(1000); root.listeners.pointermove(at(72, 20));
  root.listeners.lostpointercapture(at(72, 20, { target: t.el('reader-title') }));
  root.listeners.lostpointercapture(at(72, 20, { target: root, pointerId: 2 }));
  root.listeners.pointercancel(at(72, 20, { pointerId: 2 }));
  assert.equal(style.transform, 'translateX(32px)', 'the swipe survives transferring capture or another pointer ending');
  root.listeners.pointermove(at(200, 28));
  assert.equal(style.transform, 'translateX(160px)');
  t.ui.setNow(1100); root.listeners.pointerup(at(200, 28));
  assert.equal(root.hidden, true);
  assert.equal(t.el('sheet-root').hidden, false);
});

test('reader swipe ignores the mouse, buttons, vertical scrolls and a second finger', async () => {
  const t = readerSetup();
  const style = {};
  const root = t.el('reader-root');
  root.style = style;
  root.classList = { add() {}, remove() {}, toggle() {} };
  root.getBoundingClientRect = () => ({ left: 0 });
  await openSheetWithPreview(t);
  await t.tap('agent', 0);
  await t.settle();

  const ev = (x, y, extra = {}) => ({
    clientX: x, clientY: y, pointerId: 1, pointerType: 'touch', isPrimary: true,
    target: { closest: () => null },
    currentTarget: { setPointerCapture() {} },
    ...extra,
  });
  root.listeners.pointerdown(ev(10, 40, { pointerType: 'mouse' }));
  root.listeners.pointermove(ev(220, 40, { pointerType: 'mouse' }));
  root.listeners.pointerup(ev(220, 40, { pointerType: 'mouse' }));
  assert.equal(root.hidden, false, 'mouse must not dismiss');

  root.listeners.pointerdown(ev(10, 40, {
    target: { closest: s => (s.includes('button') ? {} : null) },
  }));
  root.listeners.pointerup(ev(220, 40));
  assert.equal(root.hidden, false, 'a button press is not a swipe');

  root.listeners.pointerdown(ev(10, 40));
  t.ui.setNow(100); root.listeners.pointermove(ev(30, 120));
  assert.equal(style.transform || '', '', 'vertical scroll cancels the swipe');
  root.listeners.pointerup(ev(220, 40));
  assert.equal(root.hidden, false);

  root.listeners.pointerdown(ev(10, 40));
  root.listeners.pointermove(ev(180, 44, { pointerId: 2 }));
  root.listeners.pointerup(ev(220, 40, { pointerId: 2 }));
  assert.equal(root.hidden, false, 'another pointer cannot finish this swipe');
  root.listeners.pointermove(ev(180, 44));
  root.listeners.pointercancel(ev(180, 44));
  root.listeners.pointerup(ev(220, 40));
  assert.equal(style.transform, '', 'the swipe resets when the browser cancels its active pointer');
  assert.equal(root.hidden, false);
});

test('the reader makes the sheet beneath it inert and gives it back when it closes', async () => {
  const t = readerSetup();
  await openSheetWithPreview(t);
  assert.notEqual(t.el('sheet-root').inert, true);
  await t.tap('agent', 0);
  await t.settle();
  assert.equal(t.el('sheet-root').inert, true);
  await t.el('reader-back').listeners.click();
  await t.settle();
  assert.equal(t.el('sheet-root').inert, false);
});

test('a send closes the sheet immediately and tags the card 已送出, then 尚無回應 if the agent stays silent', async () => {
  const clock = { now: 5_000_000 };
  const FakeDate = class extends Date { static now() { return clock.now; } };
  const ui = dashboard({ globals: { Date: FakeDate },
    fetchRequest: async url => response(url === '/api/preview' ? FULL : { ok: true }) });
  const a = sheetAgent({ state: 'WAIT', pending: true, category: 'wait' });
  ui.render({ agents: [a] });
  ui.open(a);
  await settle();
  ui.elements.get('sheet-text').value = 'go';
  await ui.elements.get('sheet-form').listeners.submit({ preventDefault() {} });
  assert.equal(ui.elements.get('sheet-root').hidden, true);
  const tag = () => {
    ui.render({ agents: [a] });
    const hit = ui.elements.get('list').innerHTML.match(/class="sent-tag( stalled)?">([^<]*)</);
    return hit ? [hit[1] || '', hit[2]] : null;
  };
  clock.now += 7999;
  assert.deepEqual(tag(), ['', '已送出']);
  clock.now += 2;
  assert.deepEqual(tag(), [' stalled', '已送出 · 尚無回應'], 'still waiting after 8 s: say so instead of going quiet');
  clock.now += 22000;
  assert.equal(tag(), null, 'the warning does not linger past 30 s');
});

function actionHarness({ flipAtRead = 0 } = {}) {
  const reads = [];
  const waiting = { ...agent('lab', 'WAIT'), category: 'wait', updated: 100 };
  const running = { ...waiting, state: 'RUNNING', category: 'running', updated: 101 };
  let gate = null;
  const harness = {
    reads,
    hold() { harness.release = null; gate = new Promise(resolve => { harness.release = resolve; }); },
    free() { harness.release(); gate = null; },
  };
  const ui = dashboard({
    allowFleetFetch: true,
    // Backoff waits run at once; the 15 s request timeout must never fire.
    globals: { setTimeout: (fn, ms) => { if (ms < 15000) setImmediate(fn); } },
    fetchRequest: async url => {
      if (url === '/api/fleet/plan') return response({ ok: true, hosts: [{ name: 'lab' }], version: 'v' });
      reads.push(url);
      if (gate) await gate;
      const flipped = flipAtRead && reads.length >= flipAtRead;
      return response({ ok: true, hosts: [{ name: 'lab', ok: true }], agents: [flipped ? running : waiting], summary: {} });
    },
  });
  harness.ui = ui;
  harness.key = 'lab|%1|123';
  // The page already starts a refresh of its own on load; wait for it so the counts below start from one read.
  harness.idle = async () => { while (vm.runInContext('refreshInFlight', ui.context)) await new Promise(resolve => setImmediate(resolve)); };
  return harness;
}

test('after an action the card is re-read on a backoff and stops as soon as the agent visibly changes', async () => {
  const h = actionHarness({ flipAtRead: 4 });
  await h.idle();
  assert.equal(h.reads.length, 1);
  vm.runInContext(`sentAt.set(${JSON.stringify(h.key)}, Date.now())`, h.ui.context);
  await h.ui.context.refreshAfterAction(h.key);
  assert.equal(h.reads.length, 4, 'initial read plus three re-reads, then it stops: the agent reported running');
  assert.equal(vm.runInContext(`sentAt.has(${JSON.stringify(h.key)})`, h.ui.context), false, 'the sent tag is retired once the agent reacts');
});

test('an action re-reads every step of the backoff when the agent stays silent, even if a poll was already in flight', async () => {
  const h = actionHarness();
  await h.idle();
  h.hold();
  const inFlight = h.ui.context.refresh(); // a poll that predates the action
  await settle();
  const watch = h.ui.context.refreshAfterAction(h.key);
  await settle();
  assert.equal(h.reads.length, 2, 'the action waits for the in-flight poll instead of being skipped');
  h.free();
  await Promise.all([inFlight, watch]);
  const steps = vm.runInContext('ACTION_RECHECK_AT_MS.length', h.ui.context);
  assert.equal(h.reads.length, 2 + steps, 'one fresh read per backoff step after the stale poll finished');
});

test('coming back to the tab refreshes at once, but not when the data is already fresh', async () => {
  const h = actionHarness();
  await h.idle();
  assert.equal(h.reads.length, 1);
  h.ui.visibility('visible');
  h.ui.document.listeners.visibilitychange();
  await settle();
  assert.equal(h.reads.length, 1, 'a poll finished moments ago, so nothing is re-read');
  h.ui.visibility('hidden');
  h.ui.document.listeners.visibilitychange();
  assert.equal(h.reads.length, 1, 'hiding the tab never triggers a read');
  vm.runInContext('lastSuccessAt = Date.now() - 6000', h.ui.context); // the tab sat in the background for a while
  h.ui.visibility('visible');
  h.ui.document.listeners.visibilitychange();
  await h.idle();
  assert.equal(h.reads.length, 2, 'stale data is replaced the moment the tab is visible again');
});

test('once the agent has been seen running, a quick finish does not bring the sent tag back', async () => {
  const clock = { now: 9_000_000 };
  const FakeDate = class extends Date { static now() { return clock.now; } };
  const ui = dashboard({ globals: { Date: FakeDate }, fetchRequest: async url => response(url === '/api/preview' ? FULL : { ok: true }) });
  const wait = sheetAgent({ state: 'WAIT', pending: true, category: 'wait' });
  ui.render({ agents: [wait] });
  ui.open(wait);
  await settle();
  await ui.elements.get('sheet-form').listeners.submit({ preventDefault() {} });
  ui.render({ agents: [{ ...wait, state: 'RUNNING', pending: false, category: 'running' }] });
  clock.now += 3000;
  ui.render({ agents: [{ ...wait, state: 'IDLE', pending: false, category: 'review', needs_review: true, revision: 2, acknowledged: 1 }] });
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /sent-tag/);
});

test('long latest prompts are measured for the fade once the sheet is visible, not only while it is still hidden', () => {
  const seen = [];
  const doc = { querySelectorAll: selector => { seen.push([selector, ui.elements.get('sheet-root').hidden]); return []; } };
  const ui = dashboard({ document: doc, fetchRequest: async () => new Promise(() => {}) });
  ui.elements.get('sheet-root').hidden = true; // as in the real page: closed sheets are display:none
  const a = sheetAgent();
  ui.render({ agents: [a] });
  seen.length = 0;
  ui.open(a);
  const sheetCalls = seen.filter(([selector]) => selector.includes('.sheet-preview .preview-line.user'));
  assert.equal(sheetCalls[0][1], true, 'the first render happens before the sheet is shown');
  assert.equal(sheetCalls.some(([, hidden]) => hidden === false), true, 'and it is measured again once visible');
});

test('the path toggle state is reflected in the markup after a refresh, and a stale fresh-label is reset on open', async () => {
  const { ui } = await sheetWith();
  const attrs = {};
  const button = { setAttribute: (k, v) => { attrs[k] = v; } };
  ui.elements.get('sheet-env').listeners.click({ target: { closest: s => (s === '[data-toggle-path]' ? button : null) } });
  ui.refreshPreview();
  await settle();
  assert.match(ui.elements.get('sheet-env').innerHTML, /data-toggle-path aria-expanded="true"/);
  ui.elements.get('sheet-refresh-label').textContent = '有新訊息';
  ui.close();
  ui.open(sheetAgent());
  assert.equal(ui.elements.get('sheet-refresh-label').textContent, '重新整理內容');
  assert.match(ui.elements.get('sheet-env').innerHTML, /data-toggle-path aria-expanded="false"/);
});

test('the refresh button keeps the verb in its accessible name while it shows only 有新訊息', () => {
  const attrs = {};
  const ui = dashboard();
  const button = ui.elements.get('sheet-refresh');
  button.setAttribute = (k, v) => { attrs[k] = v; };
  button.classList = { toggle() {}, add() {}, remove() {} };
  ui.context.setRefreshLabel(true);
  assert.equal(ui.elements.get('sheet-refresh-label').textContent, '有新訊息');
  assert.match(attrs['aria-label'], /重新整理/);
});

test('closing the sheet hands focus back to the card that opened it', () => {
  const focused = [];
  const a = sheetAgent();
  const ui = dashboard({ document: { querySelector: s => (s.includes('.card-open') ? { focus: () => focused.push(s) } : null) } });
  ui.render({ agents: [a] });
  ui.open(a);
  ui.close();
  assert.equal(focused.length, 1);
  assert.match(focused[0], /lab\|%1\|123/);
});

test('the transcript cannot chain scrolling into the page, and motion respects reduced-motion', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /\.sheet-preview \{[^}]*overscroll-behavior: contain/);
  assert.match(html, /@media \(prefers-reduced-motion: no-preference\) \{\s*\.sheet \{ transition/);
});

const CODEX_QUESTIONS = [
  { id: '["request_user_input_async","call_1",0]', group: '["request_user_input_async","call_1",0]', title: '第 2 項 Staging 要怎麼處理？',
    header: '', options: [{ label: '保留每次 PR push（建議）', description: '' }, { label: '延後到<合併>前', description: '' }], multi: false, free_text: true },
  { id: '["request_user_input_async","call_2",0]', group: '["request_user_input_async","call_2",0]', title: 'Naming?',
    header: '', options: [], multi: false, free_text: true },
];
const CLAUDE_QUESTIONS = [
  { id: 'toolu_1:0', group: 'toolu_1', title: 'Which database?', header: 'DB',
    options: [{ label: 'Postgres', description: 'Relational' }, { label: 'SQLite', description: 'Embedded' }], multi: false, free_text: true },
  { id: 'toolu_1:1', group: 'toolu_1', title: 'Features?', header: 'Feat',
    options: [{ label: 'Logs', description: '' }, { label: 'Metrics', description: '' }, { label: 'Traces', description: '' }], multi: true, free_text: false },
];

function askSetup(questions, answer = () => jsonReply({ ok: true })) {
  const calls = [];
  const ui = dashboard({
    fetchRequest: async (url, options) => {
      const body = JSON.parse(options.body);
      calls.push({ url, body });
      if (url === '/api/preview') return jsonReply({ ...PREVIEW, questions });
      if (url === '/api/answer') return answer(body);
      return jsonReply({ ok: true });
    },
  });
  const current = { ...agent('lab', 'WAIT'), project: 'demo' };
  const el = id => ui.elements.get(id);
  const target = (selector, value) => ({ closest: s => (s === selector ? value : null) });
  return {
    ui, el, calls, current,
    answers: () => calls.filter(call => call.url === '/api/answer'),
    pick: (qid, option) => el('sheet-ask').listeners.click({ target: target('.ask-option', { dataset: { qid, option: String(option) } }) }),
    submit: group => el('sheet-ask').listeners.click({ target: target('.ask-submit', { dataset: { group } }) }),
    type: (qid, value, key) => {
      const input = { value, dataset: { qid }, parentNode: null };
      el('sheet-ask').listeners.input({ target: target('.ask-other', input) });
      if (key) el('sheet-ask').listeners.keydown({ key, isComposing: false, preventDefault() {}, target: target('.ask-other', input) });
    },
    async open() {
      ui.render({ agents: [current] });
      ui.open(current);
      await flush(); await flush();
    },
  };
}

test('pending questions from the preview render as a tray with numbered, escaped options', async () => {
  const t = askSetup(CODEX_QUESTIONS);
  await t.open();
  const html = t.el('sheet-ask').innerHTML;
  assert.equal(t.el('sheet-ask').hidden, false);
  assert.match(html, /第 2 項 Staging 要怎麼處理？/);
  assert.match(html, /<span class="ask-key" aria-hidden="true">1<\/span>/);
  assert.match(html, /延後到&lt;合併&gt;前/);
  assert.doesNotMatch(html, /<合併>/);
  assert.match(html, /placeholder="其他回答（自行輸入）"/);
  assert.match(html, /placeholder="輸入回答"/);
  assert.equal((html.match(/class="ask-submit"/g) || []).length, 2, 'Codex questions are answered one by one');
  const plain = askSetup([]);
  await plain.open();
  assert.equal(plain.el('sheet-ask').hidden, true);
  assert.equal(plain.el('sheet-ask').innerHTML, '');
});

test('a picked option is sent to the pane host and the last answer returns to the dashboard', async () => {
  const t = askSetup(CODEX_QUESTIONS.slice(0, 1));
  await t.open();
  t.pick(CODEX_QUESTIONS[0].id, 1);
  assert.match(t.el('sheet-ask').innerHTML, /aria-checked="true" data-qid="[^"]+" data-option="1"/);
  await t.submit(CODEX_QUESTIONS[0].group);
  await flush();
  assert.deepEqual(t.answers().map(call => call.body), [{
    host: 'lab', pane: '%1', pid: '123', group: CODEX_QUESTIONS[0].group, answers: [{ id: CODEX_QUESTIONS[0].id, option: 1 }],
  }]);
  assert.equal(t.el('sheet-root').hidden, true);
});

test('typed text replaces the option, Enter submits it, and nothing is sent until each question is answered', async () => {
  const t = askSetup(CODEX_QUESTIONS);
  await t.open();
  await t.submit(CODEX_QUESTIONS[1].group);
  assert.equal(t.answers().length, 0);
  assert.match(t.el('sheet-ask').innerHTML, /ask-status bad" role="status">請先選擇或輸入回答/);
  t.pick(CODEX_QUESTIONS[0].id, 0);
  t.type(CODEX_QUESTIONS[0].id, '  我自己的答案 ', 'Enter');
  await flush(); await flush();
  assert.deepEqual(t.answers()[0].body.answers, [{ id: CODEX_QUESTIONS[0].id, text: '我自己的答案' }]);
  // The other question stays open in the sheet after this one is answered.
  assert.equal(t.el('sheet-root').hidden, false);
  assert.doesNotMatch(t.el('sheet-ask').innerHTML, /Staging/);
  assert.match(t.el('sheet-ask').innerHTML, /Naming\?/);
  assert.equal(t.el('sheet-status').textContent, '已送出回答');
});

test('a Claude question group is answered in one request, including multi-select choices', async () => {
  const t = askSetup(CLAUDE_QUESTIONS);
  await t.open();
  const html = t.el('sheet-ask').innerHTML;
  assert.equal((html.match(/class="ask-submit"/g) || []).length, 1);
  assert.match(html, /問題 1\/2 · DB/);
  assert.match(html, /role="checkbox"/);
  assert.equal((html.match(/class="ask-other"/g) || []).length, 1, 'multi-select has no typed answer');
  t.pick('toolu_1:0', 0);
  await t.submit('toolu_1');
  assert.match(t.el('sheet-ask').innerHTML, /每一題都要先選擇或輸入回答/);
  t.pick('toolu_1:1', 2);
  t.pick('toolu_1:1', 0);
  t.pick('toolu_1:1', 2);
  t.pick('toolu_1:1', 1);
  await t.submit('toolu_1');
  await flush();
  assert.deepEqual(t.answers()[0].body.answers, [{ id: 'toolu_1:0', option: 0 }, { id: 'toolu_1:1', options: [0, 1] }]);
});

test('a refused answer keeps the choices and shows why, including for an outdated peer', async () => {
  let reply = { ok: false, error: 'Codex 沒有接受這個回答' };
  const t = askSetup(CODEX_QUESTIONS.slice(0, 1), () => jsonReply(reply, 409));
  await t.open();
  t.pick(CODEX_QUESTIONS[0].id, 1);
  await t.submit(CODEX_QUESTIONS[0].group);
  await flush();
  let html = t.el('sheet-ask').innerHTML;
  assert.match(html, /ask-status bad" role="status">Codex 沒有接受這個回答/);
  assert.match(html, /aria-checked="true" data-qid="[^"]+" data-option="1"/);
  assert.match(html, />送出回答</);
  assert.equal(t.el('sheet-root').hidden, false);
  reply = { ok: false, error: 'peer is running an older tmux-attn without this feature' };
  await t.submit(CODEX_QUESTIONS[0].group);
  await flush();
  assert.match(t.el('sheet-ask').innerHTML, /版本較舊/);
});

test('controls rendered inside an agent-written question title are ignored', async () => {
  const t = askSetup(CODEX_QUESTIONS.slice(0, 1));
  await t.open();
  const inTitle = (selector, value) => ({ closest: s => (s === '.ask-title' ? {} : s === selector ? value : null) });
  t.el('sheet-ask').listeners.click({ target: inTitle('.ask-option', { dataset: { qid: CODEX_QUESTIONS[0].id, option: '1' } }) });
  await t.el('sheet-ask').listeners.click({ target: inTitle('.ask-submit', { dataset: { group: CODEX_QUESTIONS[0].group } }) });
  await flush();
  assert.equal(t.answers().length, 0);
  assert.doesNotMatch(t.el('sheet-ask').innerHTML, /aria-checked="true"/);
});


// ---- model badge

test('the card shows the short model label and leaves the effort and full id for the sheet', () => {
  const ui = dashboard();
  const a = sheetAgent({ model: 'gpt-6.1-sol', model_label: 'gpt-6.1-sol', effort: 'xhigh' });
  ui.render({ agents: [a] });
  const list = ui.elements.get('list').innerHTML;
  assert.match(list, /class="model">gpt-6\.1-sol</);
  assert.doesNotMatch(list, /xhigh/);
});

test('the sheet meta row spells out the full model id and reasoning effort', () => {
  const ui = dashboard();
  const a = sheetAgent({ model: 'claude-sonnet-5-5', model_label: 'sonnet 5.5', effort: 'xhigh' });
  ui.render({ agents: [a] });
  ui.open(a);
  const env = ui.elements.get('sheet-env').innerHTML;
  assert.match(env, /class="model">claude-sonnet-5-5</);
  assert.match(env, /class="effort">xhigh</);
});

test('agents without a known model render no model chip', () => {
  const ui = dashboard();
  const a = sheetAgent({ model: '', model_label: '', effort: '' });
  ui.render({ agents: [a] });
  ui.open(a);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /class="model"/);
  assert.doesNotMatch(ui.elements.get('sheet-env').innerHTML, /class="model"|class="effort"/);
});


// ---- external links

function fakeAnchor(href, tag = 'A') {
  const attrs = href === null ? {} : { href };
  return {
    tagName: tag, attrs,
    hasAttribute: name => Object.hasOwn(attrs, name),
    getAttribute: name => attrs[name] ?? null,
    setAttribute(name, value) { attrs[name] = value; },
  };
}

test('every rendered link opens in a new window without exposing the dashboard', () => {
  const ui = dashboard();
  for (const href of ['https://example.com/pr/1', 'http://100.64.0.10:7788/', '/api/agents', '#top']) {
    const link = fakeAnchor(href);
    ui.context.openLinkInNewWindow(link);
    assert.equal(link.attrs.target, '_blank', href);
    assert.equal(link.attrs.rel, 'noopener noreferrer', href);
  }
});

test('mailto links and non-link nodes are left alone', () => {
  const ui = dashboard();
  const mail = fakeAnchor('mailto:dev@example.com');
  const bare = fakeAnchor(null);
  const span = fakeAnchor('https://example.com', 'SPAN');
  for (const node of [mail, bare, span]) ui.context.openLinkInNewWindow(node);
  assert.equal(mail.attrs.target, undefined);
  assert.equal(bare.attrs.target, undefined);
  assert.equal(span.attrs.target, undefined);
});

test('markdown rendering registers the new-window hook with DOMPurify once', () => {
  const hooks = [];
  const ui = dashboard({ globals: {
    marked: { setOptions() {}, parse: text => `<p>${text}</p>` },
    DOMPurify: { addHook: (name, fn) => hooks.push([name, fn]), sanitize: html => html },
  } });
  ui.context.renderMarkdown('one');
  ui.context.renderMarkdown('two');
  assert.equal(hooks.length, 1);
  assert.equal(hooks[0][0], 'afterSanitizeAttributes');
  assert.equal(hooks[0][1], ui.context.openLinkInNewWindow);
});

function handoffAgent(project, items, overrides = {}) {
  return { ...review(project, 7, 0), ...overrides,
    handoff: { revision: 7, source: 'completed response', truncated: false, items } };
}

test('output file discovery handles spaces, Chinese punctuation, file URLs and deduplication', () => {
  const ui = dashboard();
  const text = '[report](/Users/dev/my report.html) `/home/me/a b.txt` 完成 (/Users/dev/report.html)。 '
    + 'https://example.com/a/b [web](https://example.com/c/d) [local](file:///home/me/a%20b.txt)';
  assert.deepEqual(Array.from(ui.context.outputFilePaths(text)), [
    '/Users/dev/my report.html', '/home/me/a b.txt', '/Users/dev/report.html',
  ]);
  assert.deepEqual(Array.from(ui.context.outputFilePaths('`/home/me/../secret` //host/a/b /single')), []);
  assert.deepEqual(Array.from(ui.context.outputFilePaths(
    String.raw`[report](/Users/dev/report.html "Report title") [other](/home/me/a\(b\).html)`)),
  ['/Users/dev/report.html', '/home/me/a(b).html']);
});

test('output links preserve host and original text while encoding and escaping paths', () => {
  const ui = dashboard();
  const text = '完成 `/Users/dev/報告 & <test>.html`';
  const html = ui.context.outputFilesHtml(text, agent('peer', 'DONE'), ['/Users/dev/報告 & <test>.html']);
  assert.ok(html.includes('host=peer&amp;pane=%251&amp;pid=123'));
  assert.ok(html.includes(encodeURIComponent('/Users/dev/報告 & <test>.html')));
  assert.ok(html.includes('報告 &amp; &lt;test&gt;.html'));
  assert.ok(html.includes('sig=' + encodeURIComponent(text)));
  assert.ok(html.includes('&amp;download=1'));
  assert.equal((html.match(/target="_blank" rel="noopener noreferrer"/g) || []).length, 2);
  assert.equal(ui.context.outputFilesHtml(text, null), '');
  assert.equal(ui.context.outputFilesHtml('no file', agent('peer', 'DONE')), '');
});

test('full reply offers output files while user messages remain ordinary messages', () => {
  const ui = dashboard();
  const text = '完成 `/Users/dev/report.html`';
  const route = { ...agent('peer', 'DONE'), role: 'agent' };
  assert.ok(ui.context.readerBodyHtml(text, { output_files: ['/Users/dev/report.html'] }, route).includes('輸出檔案'));
  assert.ok(!ui.context.readerBodyHtml(text, {}, { ...route, role: 'user' }).includes('輸出檔案'));
  assert.equal(text, '完成 `/Users/dev/report.html`');
});

test('file links wait for the full sheet preview instead of signing a clipped card summary', () => {
  const ui = dashboard();
  const current = { ...agent('peer', 'IDLE'), preview: { agent: '完成 `/Users/dev/report.html`…' } };
  ui.render({ agents: [current] });
  ui.open(current);
  assert.ok(!ui.elements.get('sheet-preview').innerHTML.includes('輸出檔案'));
  ui.context.renderSheetPreview({ agent: '完成 `/Users/dev/report.html`\n完整內容', output_files: ['/Users/dev/report.html'] }, true);
  assert.ok(ui.elements.get('sheet-preview').innerHTML.includes('輸出檔案'));
  assert.ok(ui.elements.get('sheet-preview').innerHTML.includes(encodeURIComponent('完成 `/Users/dev/report.html`\n完整內容')));
});

function markdownLinkDashboard() {
  return dashboard({ globals: {
    marked: { setOptions() {}, parse(raw, options) {
      return raw.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, text, href) => {
        const token = { type: 'link', href };
        options.walkTokens(token);
        return `<a href="${token.href}">${text}</a>`;
      });
    } },
    DOMPurify: { addHook() {}, sanitize: html => html },
  } });
}

test('original Markdown file links retain their label and use the owning host file API', () => {
  const ui = markdownLinkDashboard();
  const raw = '[開啟報告](/Users/dev/my report.html) [local](file:///home/me/a%20b.txt)';
  const current = agent('peer-b', 'IDLE');
  const html = ui.context.renderMarkdown(raw, { agent: current, text: raw });
  assert.ok(html.includes('href="/api/output-file?host=peer-b&pane=%251&pid=123'));
  assert.ok(html.includes('path=' + encodeURIComponent('/Users/dev/my report.html')));
  assert.ok(html.includes('path=' + encodeURIComponent('/home/me/a b.txt')));
  assert.ok(html.includes('sig=' + encodeURIComponent(raw)));
  assert.ok(html.includes('>開啟報告</a>'));
  assert.equal(raw, '[開啟報告](/Users/dev/my report.html) [local](file:///home/me/a%20b.txt)');
  assert.equal(ui.context.renderMarkdown(raw), '<a href="/Users/dev/my report.html">開啟報告</a> <a href="file:///home/me/a%20b.txt">local</a>');
});

test('web links, app routes, anchors and protocol-relative links keep their destinations', () => {
  const ui = markdownLinkDashboard();
  const raw = '[web](https://example.com/a/b) [mail](mailto:dev@example.com) '
    + '[app](/api/agents) [icon](/icons/favicon.svg) [anchor](#section) [cdn](//example.com/a/b)';
  const html = ui.context.renderMarkdown(raw, { agent: agent('peer', 'IDLE'), text: raw });
  assert.ok(!html.includes('/api/output-file'));
  for (const href of ['https://example.com/a/b', 'mailto:dev@example.com', '/api/agents', '/icons/favicon.svg', '#section', '//example.com/a/b']) {
    assert.ok(html.includes(`href="${href}"`), href);
  }
});

test('output file fragments stay on the browser URL and never enter the authorized file path', () => {
  const ui = markdownLinkDashboard();
  const raw = '[流程圖](/Users/dev/report.html#flow) [text](file:///home/me/a%20b.md#section)';
  const current = agent('peer-b', 'IDLE');
  const html = ui.context.renderMarkdown(raw, { agent: current, text: raw });
  assert.deepEqual(Array.from(ui.context.outputFilePaths(raw)), ['/Users/dev/report.html', '/home/me/a b.md']);
  const links = Array.from(html.matchAll(/href="([^"]+)"/g), match => new URL(match[1], 'http://dashboard'));
  assert.equal(links[0].searchParams.get('path'), '/Users/dev/report.html');
  assert.equal(links[0].hash, '#flow');
  assert.equal(links[0].searchParams.get('sig'), raw);
  assert.equal(links[1].pathname, '/api/output-preview');
  assert.equal(links[1].searchParams.get('path'), '/home/me/a b.md');
  assert.equal(links[1].hash, '#section');
  assert.deepEqual(Array.from(ui.context.outputFilePaths('`/tmp/report#draft.html` [report](file:///tmp/report%23draft.html)')), ['/tmp/report#draft.html']);
  const literal = ui.context.renderMarkdown('[report](file:///tmp/report%23draft.html)', { agent: current, text: raw });
  assert.equal(new URL(literal.match(/href="([^"]+)"/)[1], 'http://dashboard').searchParams.get('path'), '/tmp/report#draft.html');
  const files = ui.context.outputFilesHtml(raw, current, ['/Users/dev/report.html']);
  assert.ok(files.includes('輸出檔案'));
  assert.ok(files.includes('path=' + encodeURIComponent('/Users/dev/report.html') + '&amp;sig='));
});

test('sheet summaries, full replies and reader route original agent links without changing user links', () => {
  const ui = markdownLinkDashboard();
  const text = '[report](/Users/dev/report.html)';
  const current = { ...agent('peer-a', 'IDLE'), preview: { users: [text], agent: text + '…' } };
  ui.render({ agents: [current] });
  ui.open(current);
  const short = ui.elements.get('sheet-preview').innerHTML;
  assert.ok(short.includes('href="/api/output-file?host=peer-a'));
  assert.ok(short.includes('&sig="'), 'summary must not sign clipped text');
  assert.ok(short.includes('href="/Users/dev/report.html"'), 'user link stays unchanged');
  ui.context.renderSheetPreview({ users: [text], agent: text }, true);
  assert.ok(ui.elements.get('sheet-preview').innerHTML.includes('&sig=' + encodeURIComponent(text)));
  assert.ok(ui.context.readerBodyHtml(text, {}, { ...current, role: 'agent' }).includes('href="/api/output-file?host=peer-a'));
  assert.ok(!ui.context.readerBodyHtml(text, {}, { ...current, role: 'user' }).includes('href="/api/output-file'));
});

test('Atlas sessions use literal task context and ignore generic prompts', () => {
  const ui = dashboard();
  const ci = '對,CI 已經恢復,而且是真的跑完整套件後通過的。';
  const choices = '要你決定\n1. P1 要不要照上面做？\n2. #42 怎麼 merge？\n3. 布林欄位那一行要補嗎？';
  const blocked = '任務 e5f6a7b8 還卡在 blocked，沒有恢復選項。修 e5f6a7b8 要寫 正式環境資料，需要你同意。';
  const rows = [
    handoffAgent('Atlas', [], { pane: '%22782', preview: { users: ['status check', 'continue'], agent: ci } }),
    handoffAgent('Atlas', [], { pane: '%3', preview: { users: ['進度如何？'], agent: choices } }),
    handoffAgent('Atlas', [], { pane: '%25543', preview: { users: ['check progress'], agent: blocked } }),
    handoffAgent('Atlas', [], { pane: '%4', preview: { users: ['修正登入時的 cookie 過期問題', '繼續'], agent: '' } }),
    handoffAgent('Atlas', [], { pane: '%5', preview: { users: ['status check', 'continue'], agent: '' } }),
  ];
  ui.render({ agents: rows });
  assert.equal(ui.context.agentName(rows[4]), 'Atlas');
  assert.match(ui.context.sessionTitle(rows[0]), /對,CI 已經恢復/);
  assert.match(ui.context.sessionTitle(rows[1]), /P1 要不要照上面做？/);
  assert.match(ui.context.sessionTitle(rows[2]), /任務 e5f6a7b8 還卡在 blocked/);
  assert.match(ui.context.sessionTitle(rows[3]), /修正登入時的 cookie 過期問題/);
  assert.equal(ui.context.sessionTitle(rows[4]), 'Atlas');
  assert.doesNotMatch(ui.context.sessionTitle(rows[0]) + ui.context.sessionTitle(rows[1]) + ui.context.sessionTitle(rows[2]),
    /status check|continue|進度如何|check progress/);
  const cards = ui.elements.get('list').innerHTML;
  assert.equal((cards.match(/class="card-title">Atlas<\/span>/g) || []).length, 5);
  assert.doesNotMatch(cards, /class="card-title">[^<]*(?:status check|continue|進度如何|check progress)/,
    'prompt context stays in the preview rather than becoming the card title');
  assert.match(cards, /class="preview-line agent"[^>]*>[\s\S]*?對,CI 已經恢復/);
  assert.match(cards, /class="preview-line user"[^>]*>[\s\S]*?繼續/);
  assert.match(cards, /aria-label="開啟 Atlas"/);
  assert.ok(ui.context.sessionTitle({ ...rows[1], preview: { users: ['x'.repeat(10000)] } }).length < 100);
});

test('card title falls back to the project and does not repeat it in meta', () => {
  const ui = dashboard();
  for (const [fields, name] of [
    [{}, '未命名專案'],
    [{ repo: 'tmux' }, 'tmux'],
    [{ window: 'sample' }, 'sample'],
    [{ project: 'sample', preview: { users: ['continue'], agent: '' } }, 'sample'],
  ]) {
    const a = handoffAgent('', [], { pane: '%3', preview: { users: [], agent: '' }, ...fields });
    ui.render({ agents: [a] });
    const cards = ui.elements.get('list').innerHTML;
    assert.ok(cards.includes(`<span class="card-title">${name}</span>`));
    assert.doesNotMatch(cards, new RegExp(`<div class="env">[^<]*<span class="project">${name}`));
  }
});

test('card leads with the project and shows the session title as secondary context', () => {
  const ui = dashboard();
  const a = handoffAgent('sample', [], { pane: '%3', title: 'Sample 專案列表與內頁模組', preview: { users: [], agent: '' } });
  ui.render({ agents: [a] });
  const html = ui.elements.get('list').innerHTML;
  assert.ok(html.includes('<span class="card-title">sample</span>'));
  assert.ok(html.includes('<div class="session-context">Sample 專案列表與內頁模組</div>'));
  assert.doesNotMatch(html, /class="project"/);
  assert.doesNotMatch(cardHtmlFor({ title: '' }), /class="session-context"/);
  assert.doesNotMatch(cardHtmlFor({ project: 'sample', title: 'sample' }), /class="session-context"/);
});

test('card meta hides redundant repos and shows distinct repos with a safe small CLI icon', () => {
  const hidden = cardHtmlFor({ project: 'Atlas', repo: 'Atlas-monorepo', cli: 'CoDeX' });
  assert.match(hidden, /<span class="card-title">Atlas<\/span>/);
  assert.doesNotMatch(hidden, /Atlas-monorepo/);
  assert.match(hidden, /class="cli sm codex" title="codex"><img src="\/icons\/codex\.svg" alt="codex"/);

  const shown = cardHtmlFor({ project: 'Atlas', repo: 'company/atlas-service', title: 'Deploy API' });
  assert.match(shown, /<span class="card-title">Atlas<\/span>/);
  assert.match(shown, /<span class="repo" title="company\/atlas-service">company\/atlas-service<\/span>/);
  assert.doesNotMatch(shown, /branch|dirty/);
});

test('two or more hosts label each card and the reply sheet, including while filtered', () => {
  const ui = dashboard();
  const long = 'a-very-long-host-name';
  const hostile = '<b>"x"';
  const hosts = [
    { name: 'workstation', ok: true },
    { name: 'client-2', ok: true },
  ];
  const workstation = { ...agent('workstation', 'WAIT'), cli: 'codex', project: 'project-alpha', title: 'Fix login', pane: '%1', pid: '1' };
  const cicd = { ...agent('client-2', 'RUNNING'), cli: 'claude', project: 'project-alpha', title: 'Fix login', pane: '%2', pid: '2' };
  const weird = { ...agent(hostile, 'IDLE', true, true), project: 'other', pane: '%3', pid: '3' };
  const wide = { ...agent(long, 'IDLE', true, true), project: 'wide', pane: '%4', pid: '4' };
  ui.render({ hosts, agents: [workstation, cicd, weird, wide] });
  const list = ui.elements.get('list').innerHTML;
  const tone = ui.context.hostTone('workstation');
  assert.match(list, new RegExp(`<div class="title-line"><span class="card-title">project-alpha</span>`));
  assert.match(list, new RegExp(`<div class="env"><span class="agent-id"><span class="cli sm codex"[^]*?</span></span><span class="host-chip tone-${tone}" title="workstation">workstation</span></div>`));
  assert.match(ui.elements.get('hosts').innerHTML, new RegExp(`host-pill tone-${tone}`));
  assert.match(list, /title="client-2">client-2<\/span>/);
  assert.match(list, /aria-label="開啟 project-alpha · Fix login，workstation"/);
  assert.match(list, /title="&lt;b&gt;&quot;x&quot;">&lt;b&gt;&quot;x&quot;</);
  assert.doesNotMatch(list, /<b>/);
  const clipped = long.slice(0, 15) + '…';
  assert.match(list, new RegExp(`title="${long}">${clipped}</span>`));
  ui.open(workstation);
  const sheetHost = ui.elements.get('sheet-host');
  assert.equal(sheetHost.hidden, false);
  assert.match(sheetHost.innerHTML, new RegExp(`class="host-chip tone-${tone}" title="workstation">workstation`));
  ui.elements.get('hosts').listeners.click({
    target: { closest: () => ({ dataset: { host: 'workstation' } }) },
  });
  const filtered = ui.elements.get('list').innerHTML;
  assert.match(filtered, /title="workstation">workstation/);
  assert.doesNotMatch(filtered, /client-2/);
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /\.env > \.host-chip::after \{[^}]*border-radius: 50%;[^}]*background: var\(--host-fg/,
    'card host shows a dot in the same tone as the header host-pill');
  assert.match(html, /\.sheet-host \{/, 'the reply sheet keeps the full host chip');
});

test('a single host leaves cards and the reply sheet unlabeled', () => {
  const ui = dashboard();
  const current = { ...agent('only', 'WAIT'), cli: 'codex', project: 'project-alpha', title: 'Fix login' };
  ui.render({ hosts: [{ name: 'only', ok: true }], agents: [current] });
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /host-chip/);
  assert.match(ui.elements.get('list').innerHTML, /aria-label="開啟 project-alpha · Fix login"/);
  ui.open(current);
  const sheetHost = ui.elements.get('sheet-host');
  assert.equal(sheetHost.hidden, true);
  assert.equal(sheetHost.innerHTML, '');
});

test('card title line shows the tmux window index', () => {
  const at = cardHtmlFor({ project: 'Atlas', title: 'Deploy API', session: 'work', window_index: 3, pane_index: 1 });
  assert.match(at, /<div class="title-line"><span class="card-title">Atlas<\/span><span class="loc" title="tmux work:3\.1">3\.1<\/span>/, 'the window number follows the name; a split pane keeps its pane index');
  const zero = cardHtmlFor({ project: 'Atlas', session: 'work', window_index: 0, pane_index: 0 });
  assert.match(zero, /<span class="loc" title="tmux work:0\.0">0<\/span>/, 'index 0 is a real position and the first pane stays a window number');
  const long = cardHtmlFor({ project: 'Atlas', session: 'a-very-long-session-name', window_index: 12, pane_index: 2 });
  assert.match(long, /class="loc" title="tmux a-very-long-session-name:12\.2">12\.2</);
  const hostile = cardHtmlFor({ project: 'Atlas', session: '<b>"x"', window_index: 1, pane_index: 0 });
  assert.match(hostile, /class="loc" title="tmux &lt;b&gt;&quot;x&quot;:1\.0">1</);
  assert.doesNotMatch(hostile, /<b>/);
  const noPane = cardHtmlFor({ project: 'Atlas', session: 'work', window_index: 4 });
  assert.match(noPane, /class="loc" title="tmux work:4">4</, 'a missing pane index is left off the target');
  const noSession = cardHtmlFor({ project: 'Atlas', window_index: 4, pane_index: 0 });
  assert.match(noSession, /class="loc" title="tmux 4\.0">4</, 'an empty session has no colon');
  for (const stale of [{}, { window_index: null, pane_index: null }, { window_index: '2', pane_index: '1' }]) {
    assert.doesNotMatch(cardHtmlFor({ project: 'Atlas', session: 'work', ...stale }), /class="loc"/, 'older peers send no position');
  }
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /\.card-open \{[^}]*pointer-events: none/,
    'the card-wide open button must not eat the window-number tooltip');
  assert.match(html, /\.card \.preview a \{[^}]*pointer-events: none/,
    'preview links stay inert once the open button lets pointer events through');
  const ui = dashboard();
  const split = { ...agent('lab', 'WAIT'), project: 'Atlas', session: 'work', window_index: 3, pane_index: 1, branch: 'main' };
  ui.render({ agents: [split] });
  ui.open(split);
  assert.match(ui.elements.get('sheet-env').innerHTML, /class="loc" title="tmux work:3\.1">work:3\.1</,
    'the reply sheet shows the select-pane target without hover');
});

test('card title and meta fit long English and CJK text', () => {
  const ui = dashboard();
  const project = 'demo專案'.repeat(12);
  const title = 'tmux工作流'.repeat(11);
  const prompt = '我貼了 latest prompt';
  const a = handoffAgent(project, [], { title, preview: { users: [prompt], agent: '' } });
  ui.render({ agents: [a] });
  const cards = ui.elements.get('list').innerHTML;
  assert.ok(cards.includes(`<div class="title-line"><span class="card-title">${project}</span>`));
  assert.doesNotMatch(cards, /class="project"/);
  assert.ok(cards.includes(`<div class="session-context">${title}</div>`));
  assert.equal((cards.replace(/aria-label="[^"]*"/g, '').match(/我貼了 latest prompt/g) || []).length, 1);
  assert.ok(cards.includes(`aria-label="開啟 ${project} · ${title}"`));
  ui.render({ agents: [{ ...a, title: '' }] });
  const promptCard = ui.elements.get('list').innerHTML;
  assert.ok(promptCard.includes(`<span class="card-title">${project}</span>`));
  assert.equal((promptCard.replace(/aria-label="[^"]*"/g, '').match(/我貼了 latest prompt/g) || []).length, 1);
  assert.match(ui.context.sessionTitle({ ...a, title: '' }), /我貼了 latest prompt/);
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /\.title \{[^}]*flex: 1;[^}]*min-width: 0;/);
  assert.match(html, /\.session-heading \{[^}]*flex: 1;[^}]*min-width: 0;/);
  assert.match(html, /\.project \{[^}]*overflow-wrap: anywhere;/);
  assert.match(html, /\.card-title \{[^}]*-webkit-line-clamp: 2;[^}]*overflow-wrap: anywhere;/);
  assert.match(html, /\.card\.review\.unread \.card-title,[\s\S]*?\.card\.running \.card-title \{[^}]*color: var\(--fg\);[^}]*font-weight: 600;/);
  assert.match(html, /\.card-title \{[^}]*font-weight: 500;/);
  assert.match(html, /\.card-status \{/);
  assert.match(html, /\.env > span \+ span::before/);
  assert.match(html, /\.title-line > \.session-context \{[^}]*min-width: 0;/);
  assert.match(html, /\.env > \.agent-id \{[^}]*flex: 0 0 auto;/, 'model must not be truncated before the repo');
  assert.doesNotMatch(html, /decision-inbox|行動收件匣|workstream-form|工作流標籤|\.inbox\b/);
});


test('composer submits with Cmd+Enter or Ctrl+Enter', () => {
  const ui = dashboard();
  const form = ui.elements.get('sheet-form');
  let submits = 0;
  form.requestSubmit = () => { submits += 1; };
  const a = { host: 'alpha', state: 'WAIT', tracked: true, pending: true, pane: '%1', pid: '9', project: 'sample' };
  ui.render({ hosts: [{ name: 'alpha', ok: true }], agents: [a] });
  ui.open(a);
  const input = ui.elements.get('sheet-text');
  input.value = 'hello from keyboard';
  let prevented = 0;
  const fire = (mods) => input.listeners.keydown({
    key: 'Enter', isComposing: false, metaKey: false, ctrlKey: false, ...mods,
    preventDefault() { prevented += 1; },
  });
  fire({});
  assert.equal(submits, 0);
  assert.equal(prevented, 0);
  fire({ metaKey: true });
  assert.equal(prevented, 1);
  assert.equal(submits, 1);
  fire({ ctrlKey: true });
  assert.equal(submits, 2);
  fire({ metaKey: true, isComposing: true });
  assert.equal(submits, 2);
});

test('sheet and reader show the same card title identity', () => {
  const ui = dashboard();
  const a = {
    host: 'alpha', state: 'IDLE', tracked: true, pending: false, needs_review: true, reviewed: true,
    pane: '%1', pid: '9', project: 'sample', title: 'Sample 專案列表與內頁模組', window: 'w1',
    branch: 'main', dirty: true, repo: 'sample-agent-project', model_label: 'sonnet 5.5',
  };
  ui.render({ hosts: [{ name: 'alpha', ok: true }], agents: [a] });
  ui.open(a);
  assert.match(ui.elements.get('sheet-title').textContent, /sample/);
  assert.equal(ui.elements.get('sheet-context').textContent, 'Sample 專案列表與內頁模組');
  assert.equal(ui.elements.get('sheet-context').hidden, false);
  assert.equal(ui.context.identityLine(a), 'sample · Sample 專案列表與內頁模組');
  assert.match(ui.elements.get('sheet-env').innerHTML, /class="branch">main</);
  assert.match(ui.elements.get('sheet-env').innerHTML, /class="dirty">dirty</);
  const cards = ui.elements.get('list').innerHTML;
  assert.doesNotMatch(cards, /class="branch"|class="dirty"/);
  assert.doesNotMatch(cards, /sample-agent-project/);
  ui.context.showReader(a, { role: 'agent', host: 'alpha', pane: '%1', pid: '9', index: 0 });
  assert.equal(ui.elements.get('reader-title').textContent, 'sample');
  assert.equal(ui.elements.get('reader-sub').textContent, 'Agent 回覆 · main · dirty · Sample 專案列表與內頁模組');
});

test('reader metadata includes branch, dirty, message role and character count', () => {
  const ui = dashboard();
  const a = { project: 'tmux', branch: 'feature/long-name-that-should-clip-somewhere-past-limit', dirty: true };
  assert.equal(ui.context.readerSubLine(a, 'agent'), `Agent 回覆 · ${ui.context.clipBranch(a.branch)} · dirty`);
  assert.equal(ui.context.readerSubLine(a, 'user', 14), `你的訊息 · ${ui.context.clipBranch(a.branch)} · dirty · 14 字`);
  assert.equal(ui.context.readerSubLine({ project: 'tmux' }, 'agent', 3), 'Agent 回覆 · 3 字');
});

test('session titles bound and escape task hints and titles while keeping project', () => {
  const ui = dashboard();
  const hostile = '<script>bad</script>' + 'x'.repeat(10000);
  const a = handoffAgent('Atlas', [], { preview: { users: [hostile] } });
  assert.ok(ui.context.sessionTitle(a).length <= a.project.length + 59);
  ui.render({ agents: [a] });
  assert.match(ui.elements.get('list').innerHTML, /class="card-title">Atlas<\/span>/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /<script>/);
  ui.render({ agents: [{ ...a, title: '<manual>' }] });
  assert.match(ui.elements.get('list').innerHTML, /class="session-context">&lt;manual&gt;<\/div>/);
  ui.render({ agents: [{ ...a, project: '<project>"&', title: '<manual>' }] });
  assert.match(ui.elements.get('list').innerHTML, /class="card-title">&lt;project&gt;&quot;&amp;<\/span>[\s\S]*?<div class="session-context">&lt;manual&gt;<\/div>/);
});

test('cards and sheets render structured task lists, deduplicate gerund activeForm, and fold completed tasks', () => {
  const ui = dashboard();
  const s6Tasks = {
    total: 5, completed: 3, in_progress: 1, pending: 1,
    items: [
      { id: 1, subject: 'Read Round 4 evidence & trace root causes', status: 'completed', active_form: '', blocked_by: [] },
      { id: 2, subject: 'Implement Round 5 layer fixes', status: 'completed', active_form: '', blocked_by: [1] },
      { id: 3, subject: 'Add unit tests & Frozen Prefix A/B tooling', status: 'completed', active_form: '', blocked_by: [2] },
      {
        id: 4,
        subject: 'Execute Frozen Prefix A/B and Full-Chain Replay evaluations',
        status: 'in_progress',
        active_form: 'executing Frozen Prefix A/B (x3) and Full-Chain Replay (20x3) evaluations',
        blocked_by: [3],
      },
      { id: 5, subject: 'Compile Round 5 evidence package & comprehensive report', status: 'pending', active_form: '', blocked_by: [4] },
    ],
  };
  const s5Tasks = {
    total: 5, completed: 1, in_progress: 1, pending: 3,
    items: [
      { id: 1, subject: 'Re-establish baseline across repos, IAM, and hosts', status: 'completed', active_form: '', blocked_by: [] },
      {
        id: 2,
        subject: 'Prepare and verify candidate on isolated state copies',
        status: 'in_progress',
        active_form: 'preparing and verifying candidate on isolated state copies',
        blocked_by: [1],
      },
      { id: 3, subject: 'Perform production data inventory and reconciliation plan', status: 'pending', active_form: '', blocked_by: [1] },
      { id: 4, subject: 'Implement and rehearse initial service-only cutover and admission barrier', status: 'pending', active_form: '', blocked_by: [2, 3] },
      { id: 5, subject: 'Execute credential rotation cutover or document remaining gate evidence', status: 'pending', active_form: '', blocked_by: [4] },
    ],
  };
  const a6 = { ...agent('local', 'RUNNING'), pane: '%6', pid: '600', project: 'sample', cli: 'pi', tasks: s6Tasks };
  const a5 = { ...agent('local', 'RUNNING'), pane: '%5', pid: '500', project: 'insightgpt', cli: 'pi', tasks: s5Tasks };
  ui.render({ agents: [a6, a5] });
  const cardsHtml = ui.elements.get('list').innerHTML;
  // Session 6 card: shows one compact progress row. The full active form stays in the sheet.
  assert.match(cardsHtml, /aria-label="任務進度 3\/5"/);
  assert.match(cardsHtml, /#4<\/span><span class="card-task-subject">Execute Frozen Prefix A\/B and Full-Chain Replay evaluations<\/span>/);
  assert.match(cardsHtml, /\+1 待辦/);
  assert.doesNotMatch(cardsHtml, /card-task-active|executing Frozen Prefix A\/B \(x3\)/);
  // Session 5 card: shows 1/5, #2 subject, +3 待辦, and deduplicates redundant gerund active_form
  assert.match(cardsHtml, /aria-label="任務進度 1\/5"/);
  assert.match(cardsHtml, /\+3 待辦/);
  assert.doesNotMatch(cardsHtml, /preparing and verifying candidate on isolated state copies/);

  // Open sheet for Session 5 and verify dependency badges (resolved #1 vs blocked #2, #3) and fold toggle
  ui.open(a5);
  const sheetTasks = ui.elements.get('sheet-tasks');
  assert.equal(sheetTasks.hidden, false);
  assert.match(sheetTasks.innerHTML, /task-dep resolved" title="前置 #1 已完成">⛓ #1<\/span>/);
  assert.match(sheetTasks.innerHTML, /task-dep blocked" title="等待前置 #2">⛓ #2<\/span><span class="task-dep blocked" title="等待前置 #3">⛓ #3<\/span>/);
  assert.match(sheetTasks.innerHTML, /收合已完成 \(1\)/);
  ui.open(a6);
  assert.match(sheetTasks.innerHTML, /executing Frozen Prefix A\/B \(x3\) and Full-Chain Replay \(20x3\) evaluations/);
  ui.open(a5);

  // Toggle fold for completed tasks
  sheetTasks.listeners.click({ target: { closest: sel => sel === '[data-tasks-done-toggle]' ? {} : null } });
  assert.match(sheetTasks.innerHTML, /展開已完成 \(1\)/);
  assert.doesNotMatch(sheetTasks.innerHTML, /Re-establish baseline across repos/);
});

test('poll interval is 20 seconds and meta reflects 20s refresh', () => {
  const intervals = [];
  const ui = dashboard({
    globals: {
      setInterval: (_fn, ms) => intervals.push(ms),
    },
  });
  assert.ok(intervals.includes(20000), 'fleet poll runs every 20000ms');
  ui.render({ hosts: [{ name: 'local', ok: true }], agents: [] });
  assert.match(ui.elements.get('meta').textContent, /約 20 秒更新/);
});

test('favicon red dot, document title and app badge track wait + review and ignore later/idle/running', () => {
  const badgeCalls = [];
  const ui = dashboard({
    navigator: {
      setAppBadge: n => { badgeCalls.push(['set', n]); return Promise.resolve(); },
      clearAppBadge: () => { badgeCalls.push(['clear']); return Promise.resolve(); },
    },
  });
  const favicon = ui.elements.get('favicon');
  const dot = ui.elements.get('notify-dot');

  // Calm state: running, idle, later, shell do not light up the red dot
  ui.render({
    hosts: [{ name: 'local', ok: true }],
    agents: [
      { ...agent('local', 'RUNNING'), pane: '%1', pid: '1' },
      { ...agent('local', 'IDLE'), pane: '%2', pid: '2', needs_review: true, revision: 2, acknowledged: 2, unread: false, reviewed: true },
      { ...agent('local', 'IDLE'), pane: '%3', pid: '3', needs_review: true, revision: 3, acknowledged: 1, unread: true, later: true },
      { ...agent('local', 'SHELL', false), pane: '%4', pid: '4' },
    ],
  });
  assert.equal(ui.document.title, 'Attention');
  assert.equal(favicon.dataset.badge, 'none');
  assert.equal(favicon.dataset.count, '0');
  assert.equal(dot.hidden, true);
  assert.doesNotMatch(decodeURIComponent(favicon.href), /#ef4444/);
  assert.deepEqual(badgeCalls.at(-1), ['clear']);

  // Review + wait light up the red dot and update title count
  ui.render({
    hosts: [{ name: 'local', ok: true }],
    agents: [
      { ...agent('local', 'WAIT'), pane: '%1', pid: '1' },
      { ...agent('local', 'IDLE'), pane: '%2', pid: '2', category: 'review', needs_review: true, revision: 2, acknowledged: 1, unread: true },
      { ...agent('local', 'RUNNING'), pane: '%3', pid: '3' },
    ],
  });
  assert.equal(ui.document.title, '(2) Attention');
  assert.equal(favicon.dataset.badge, 'wait');
  assert.equal(favicon.dataset.count, '2');
  assert.equal(dot.hidden, false);
  assert.match(decodeURIComponent(favicon.href), /#ef4444/);
  assert.deepEqual(badgeCalls.at(-1), ['set', 2]);
});

test('notification toggle manages permission, persists preference and fires edge-triggered browser notifications', async () => {
  const storage = new Map();
  const localStorage = {
    getItem: k => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  };
  const created = [];
  let focused = 0;
  class FakeNotification {
    static permission = 'default';
    static async requestPermission() {
      FakeNotification.permission = 'granted';
      return FakeNotification.permission;
    }
    constructor(title, options) {
      this.title = title;
      this.options = options;
      this.closed = false;
      created.push(this);
    }
    close() {
      this.closed = true;
    }
  }
  const ui = dashboard({
    window: { focus: () => { focused += 1; }, Notification: FakeNotification },
    globals: { localStorage, Notification: FakeNotification },
  });
  const btn = ui.elements.get('notify-toggle');
  const label = ui.elements.get('notify-label');
  assert.equal(btn.hidden, false);
  assert.equal(btn.dataset.state, 'off');
  assert.equal(label.textContent, '通知');

  // Enable notifications via header button click
  await btn.listeners.click();
  assert.equal(btn.dataset.state, 'on');
  assert.equal(btn.getAttribute !== undefined ? true : true, true);
  assert.equal(label.textContent, '通知開啟');
  assert.equal(storage.get('tmux-attn:notify'), '1');

  // First render for a host seeds existing wait/review sessions without firing notifications
  const waitAgent = {
    ...agent('alpha', 'WAIT'),
    pane: '%1', pid: '10', project: 'Atlas', title: 'Deploy API', revision: 1,
    preview: { users: ['Deploy staging'], agent: 'Should I proceed with migration?' },
  };
  const runAgent = {
    ...agent('alpha', 'RUNNING'),
    pane: '%2', pid: '20', project: 'Sampleapp', title: 'Auth flow', revision: 1,
    preview: { users: ['Fix auth'], agent: 'Working on token refresh' },
  };
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true, pending: true }], agents: [waitAgent, runAgent] });
  assert.equal(created.length, 0, 'initial host snapshot never spams notifications');

  // Progressive arrival of pending host beta also seeds without notifying
  const betaReview = {
    ...agent('beta', 'IDLE'),
    pane: '%9', pid: '90', project: 'Billing', category: 'review', needs_review: true, unread: true, revision: 2, acknowledged: 1,
    preview: { users: ['Audit invoices'], agent: 'All 42 invoices verified.' },
  };
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [waitAgent, runAgent, betaReview] });
  assert.equal(created.length, 0, 'progressive host slice seeds without firing notifications');

  // Next poll with unchanged wait/review states does not fire duplicate notifications
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [waitAgent, runAgent, betaReview] });
  assert.equal(created.length, 0);

  // Transition of runAgent from RUNNING -> WAIT fires a notification
  const nowWaiting = {
    ...runAgent,
    state: 'WAIT',
    category: 'wait',
    revision: 2,
    preview: { users: ['Fix auth'], agent: 'Need confirmation on cookie domain' },
  };
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [waitAgent, nowWaiting, betaReview] });
  assert.equal(created.length, 1);
  assert.equal(created[0].title, '🙋 等待回覆 · Sampleapp · Auth flow');
  assert.match(created[0].options.body, /^\[alpha\] Need confirmation on cookie domain/);
  assert.equal(created[0].options.tag, 'tmux-attn:alpha|%2|20');

  // Clicking the notification focuses the window, opens that agent's sheet, and closes the notification
  created[0].onclick();
  assert.equal(focused, 1);
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  assert.match(ui.elements.get('sheet-title').textContent, /Sampleapp/);
  assert.equal(created[0].closed, true);
  ui.close();

  // Transition to review with a newer revision fires a review notification
  const nowReview = {
    ...nowWaiting,
    state: 'IDLE',
    category: 'review',
    needs_review: true,
    unread: true,
    revision: 3,
    acknowledged: 1,
    preview: { users: ['Fix auth'], agent: 'Completed cookie domain update and tests pass.' },
  };
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [waitAgent, nowReview, betaReview] });
  assert.equal(created.length, 2);
  assert.equal(created[1].title, '👀 待看 · Sampleapp · Auth flow');
  assert.match(created[1].options.body, /^\[alpha\] Completed cookie domain update and tests pass\./);

  // Toggling notifications off stops new notifications
  await btn.listeners.click();
  assert.equal(btn.dataset.state, 'off');
  assert.equal(storage.get('tmux-attn:notify'), undefined);
  const newerWait = { ...waitAgent, revision: 5 };
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [newerWait, nowReview, betaReview] });
  assert.equal(created.length, 2);
});

test('provider usage stays visible across project selection and expands details with refresh', async () => {
  const calls = [];
  const sampleUsage = {
    ok: true,
    providers: ['codex', 'claude', 'cursor'],
    updated_at: Math.floor(Date.now() / 1000) - 120,
    accounts: [
      {
        provider: 'codex',
        account: 'alice@example.com',
        label: 'alice',
        plan: 'prolite',
        windows: [
          {
            key: 'secondary',
            label: 'Weekly',
            shortLabel: '週',
            usedPercent: 68,
            windowMinutes: 10080,
            resetsAt: new Date(Date.now() + 6 * 86400 * 1000).toISOString(),
            resetDescription: 'Nov 2 at 3:46 PM',
            pace: { stage: 'farAhead', deltaPercent: 56, expectedUsedPercent: 12, etaSeconds: 33800, willLastToReset: false },
          },
        ],
      },
      {
        provider: 'codex',
        account: 'bob@example.com',
        label: 'bob',
        plan: 'plus',
        windows: [
          {
            key: 'primary',
            label: 'Session',
            shortLabel: '5h',
            usedPercent: 100,
            windowMinutes: 300,
            resetsAt: new Date(Date.now() + 95 * 60 * 1000).toISOString(),
            resetDescription: '1:06 PM',
          },
          {
            key: 'secondary',
            label: 'Weekly',
            shortLabel: '週',
            usedPercent: 30,
            windowMinutes: 10080,
            resetsAt: new Date(Date.now() + 6 * 86400 * 1000).toISOString(),
            resetDescription: 'Nov 2 at 6:41 PM',
          },
        ],
      },
      {
        provider: 'claude',
        account: 'carol@example.com',
        label: 'carol',
        plan: 'Team',
        windows: [
          {
            key: 'primary',
            label: 'Session',
            shortLabel: '5h',
            usedPercent: 12,
            windowMinutes: 300,
            resetsAt: new Date(Date.now() + 180 * 60 * 1000).toISOString(),
            resetDescription: '4:20 PM',
          },
        ],
      },
      {
        provider: 'cursor',
        account: 'alice@example.com',
        label: 'alice',
        plan: 'Pro',
        windows: [
          {
            key: 'primary',
            label: 'Included',
            shortLabel: '月',
            usedPercent: 63,
            windowMinutes: 44640,
            resetsAt: new Date(Date.now() + 18 * 86400 * 1000).toISOString(),
            resetDescription: 'Resets Nov 14',
            pace: { stage: 'farAhead', deltaPercent: 21, expectedUsedPercent: 42, etaSeconds: 666233, willLastToReset: false },
          },
          {
            key: 'secondary',
            label: 'API',
            shortLabel: 'API',
            usedPercent: 88,
            windowMinutes: 44640,
            resetsAt: new Date(Date.now() + 18 * 86400 * 1000).toISOString(),
            resetDescription: 'Resets Nov 14',
          },
        ],
      },
    ],
  };

  const ui = dashboard({
    allowUsageFetch: true,
    fetchRequest: async (url) => {
      calls.push(url);
      return { ok: true, status: 200, json: async () => sampleUsage };
    },
  });

  // Show a skeleton while the quota request is in flight.
  ui.render({
    hosts: [{ name: 'work', ok: true }],
    agents: [
      filterSession('codex', 'work', 'RUNNING'),
      filterSession('claude', 'work', 'WAIT'),
      filterSession('agent', 'work', 'RUNNING'),
      filterSession('pi', 'work', 'RUNNING'),
    ],
  });
  const box = ui.elements.get('agent-usage');
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /class="skel skel-usage-toggle"/);
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls, ['/api/usage?providers=codex%2Cclaude%2Ccursor%2Cantigravity']);
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /class="usage-toggle tone-danger"[^>]*aria-expanded="false"/);
  assert.match(box.innerHTML, /class="usage-mini-gauges"/);
  assert.match(box.innerHTML, /class="usage-panel" id="usage-panel"[^>]*hidden/);
  assert.doesNotMatch(box.innerHTML, /skel-usage-toggle/);

  const providerMarkup = box.innerHTML;
  for (const name of ['work-pi', 'work-agent', '']) {
    pickProject(ui, name);
    assert.equal(box.hidden, false);
    assert.equal(box.innerHTML, providerMarkup);
  }
  assert.deepEqual(calls, ['/api/usage?providers=codex%2Cclaude%2Ccursor%2Cantigravity']);

  box.listeners.click({ target: { closest: sel => sel === '[data-usage-toggle]' ? {} : null } });
  assert.match(box.innerHTML, /class="usage-toggle tone-danger"[^>]*aria-expanded="true"/);
  assert.match(box.innerHTML, /class="usage-panel" id="usage-panel">/);
  assert.doesNotMatch(box.innerHTML, /id="usage-panel"[^>]*hidden/);
  assert.match(box.innerHTML, /剩 32%/);
  assert.match(box.innerHTML, /剩 0%/);
  assert.match(box.innerHTML, /class="usage-bar-expected" style="left:88%"/);
  assert.match(box.innerHTML, /超前 56% · 預計 9h 24m 後用盡/);
  assert.match(box.innerHTML, /已用盡/);
  assert.doesNotMatch(box.innerHTML, /可撐到重置/);

  // 5. Clicking refresh forces a refresh=1 call and keeps panel open
  box.listeners.click({ target: { closest: sel => sel === '[data-usage-refresh]' ? {} : null } });
  await new Promise(r => setImmediate(r));
  assert.equal(calls.at(-1), '/api/usage?providers=codex%2Cclaude%2Ccursor%2Cantigravity&refresh=1');
  assert.doesNotMatch(box.innerHTML, /id="usage-panel"[^>]*hidden/);

  // 6. Clicking close button or toggling collapses the inline panel
  box.listeners.click({ target: { closest: sel => sel === '[data-usage-close]' ? {} : null } });
  assert.match(box.innerHTML, /id="usage-panel"[^>]*hidden/);
  assert.match(box.innerHTML, /class="usage-toggle tone-danger"[^>]*aria-expanded="false"/);
  box.listeners.click({ target: { closest: sel => sel === '[data-usage-toggle]' ? {} : null } });
  assert.doesNotMatch(box.innerHTML, /id="usage-panel"[^>]*hidden/);
  assert.match(box.innerHTML, /class="usage-toggle tone-danger"[^>]*aria-expanded="true"/);
  box.listeners.click({ target: { closest: sel => sel === '[data-usage-toggle]' ? {} : null } });
  assert.match(box.innerHTML, /id="usage-panel"[^>]*hidden/);
  assert.match(box.innerHTML, /class="usage-toggle tone-danger"[^>]*aria-expanded="false"/);
});

test('quota failures and unavailable snapshots finish loading and let the user retry', async () => {
  for (const failure of [
    async () => ({ok: false, status: 500}),
    async () => { throw new Error('network unavailable'); },
    async () => ({ok: true, json: async () => ({ok: true, host: 'local', providers: ['codex'], accounts: [], provider_status: {codex: {state: 'unavailable'}}})}),
  ]) {
    let retry = false;
    const ui = dashboard({allowUsageFetch: true, fetchRequest: (...args) => retry
      ? Promise.resolve({ok: true, json: async () => ({ok: true, host: 'local', providers: ['codex'], accounts: [{provider: 'codex', windows: [{label: 'Weekly', usedPercent: 25}]}]})})
      : failure(...args)});
    await ui.context.syncAgentUsage();
    const box = ui.elements.get('agent-usage');
    assert.doesNotMatch(box.innerHTML, /skel-usage-toggle/);
    assert.match(box.innerHTML, /暫時無法讀取用量/);
    assert.match(box.innerHTML, /data-usage-refresh>重試/);
    retry = true;
    box.listeners.click({target: {closest: selector => selector === '[data-usage-refresh]' ? {} : null}});
    await new Promise(resolve => setImmediate(resolve));
    assert.match(box.innerHTML, /剩 75%/);
  }
});

test('a stalled quota request has a deadline and releases the loading state when aborted', async () => {
  const controller = new AbortController();
  let deadline;
  const ui = dashboard({allowUsageFetch: true,
    globals: {AbortSignal: {timeout: ms => { deadline = ms; return controller.signal; }}},
    fetchRequest: (_url, options) => new Promise((_resolve, reject) => {
      options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true});
    }),
  });
  const request = ui.context.syncAgentUsage();
  assert.equal(deadline, 25000);
  assert.match(ui.elements.get('agent-usage').innerHTML, /skel-usage-toggle/);
  controller.abort();
  await request;
  assert.doesNotMatch(ui.elements.get('agent-usage').innerHTML, /skel-usage-toggle/);
  assert.match(ui.elements.get('agent-usage').innerHTML, /data-usage-refresh>重試/);
});

test('homepage polls an immediate refreshing snapshot and displays the completed quota', async () => {
  const timers = [];
  const calls = [];
  const ui = dashboard({allowUsageFetch: true,
    globals: {setTimeout: (callback, delay) => {if (delay === 3000) timers.push({callback, delay}); return timers.length;}},
    fetchRequest: async url => {
      calls.push(url);
      return {ok: true, json: async () => ({ok: true, host: 'local', providers: new URLSearchParams(url.split('?')[1]).get('providers').split(','),
        provider_status: {codex: {state: calls.length === 1 ? 'refreshing' : 'ready'}},
        accounts: calls.length === 1 ? [] : [{provider: 'codex', windows: [{label: 'Weekly', usedPercent: 25}]}],
      })};
    },
  });
  await ui.context.syncAgentUsage();
  assert.match(ui.elements.get('agent-usage').innerHTML, /更新用量中/);
  assert.doesNotMatch(ui.elements.get('agent-usage').innerHTML, /skel-usage-toggle/);
  await ui.context.syncAgentUsage();
  assert.equal(calls.length, 1, 'normal refresh retains the existing cache cadence');
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 3000);
  await timers[0].callback();
  assert.equal(calls[1], '/api/usage?providers=codex');
  assert.match(ui.elements.get('agent-usage').innerHTML, /剩 75%/);
  assert.equal(timers.length, 1, 'ready snapshots stop the short poll');
});

test('homepage short quota polling is bounded when the collector remains refreshing', async () => {
  const timers = [];
  let calls = 0;
  const ui = dashboard({allowUsageFetch: true,
    globals: {setTimeout: (callback, delay) => {if (delay === 3000) timers.push(callback); return timers.length;}},
    fetchRequest: async () => {
      calls++;
      return {ok: true, json: async () => ({ok: true, providers: ['codex'], accounts: [], provider_status: {codex: {state: 'refreshing'}}})};
    },
  });
  await ui.context.syncAgentUsage();
  for (let i = 0; i < timers.length && i < 20; i++) await timers[i]();
  assert.equal(calls, 11);
  assert.equal(timers.length, 10);
  assert.doesNotMatch(ui.elements.get('agent-usage').innerHTML, /skel-usage-toggle/);
  assert.match(ui.elements.get('agent-usage').innerHTML, /暫時無法讀取用量/);
});

test('untracked shell cards show last 3 lines and toggle inline up to 12 lines without opening the sheet', () => {
  const lines12 = Array.from({ length: 12 }, (_, i) => `2026-10-28T21:00:${String(i + 1).padStart(2, '0')} #<${i + 1}>`);
  const shell12 = {
    ...agent('lab', 'SHELL', false),
    pane: '%10',
    pid: '41440',
    project: 'jkbb',
    preview: { users: [], agent: '', lines: lines12 },
  };
  const shell2 = {
    ...agent('lab', 'SHELL', false),
    pane: '%11',
    pid: '41441',
    project: 'short-shell',
    preview: { users: [], agent: '', lines: ['prompt $ ls', 'README.md'] },
  };
  let latestHtml = '';
  const cardNode = {
    dataset: { key: 'lab|%10|41440' },
    classList: { contains: () => false },
    contains: () => true,
    set outerHTML(html) { latestHtml = html; },
    get outerHTML() { return latestHtml; },
  };
  const ui = dashboard({
    document: {
      querySelector: sel => sel.includes('lab|%10|41440') ? cardNode : null,
    },
  });
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [shell12, shell2] });
  const list = ui.elements.get('list');
  // Short shell (<= 3 lines) renders lines with no toggle button and no expandable class.
  assert.match(list.innerHTML, /prompt \$ ls\nREADME\.md/);
  assert.equal((list.innerHTML.match(/data-shell-toggle/g) || []).length, 1);
  // 12-line shell starts collapsed showing only the last 3 lines (#10, #11, #12) with HTML escaped.
  assert.match(list.innerHTML, /class="card shell expandable" data-key="lab\|%10\|41440"/);
  assert.doesNotMatch(list.innerHTML, /#&lt;9&gt;/);
  assert.match(list.innerHTML, /#&lt;10&gt;\n.*#&lt;11&gt;\n.*#&lt;12&gt;/);
  assert.match(list.innerHTML, /data-shell-toggle aria-expanded="false">展開 12 行<\/button>/);

  // Clicking the shell card expands inline to all 12 lines and never opens the reply sheet.
  list.listeners.click({
    target: {
      closest: sel => sel === '.card[data-key]' ? cardNode : sel === '[data-shell-toggle]' ? {} : null,
    },
  });
  assert.equal(ui.elements.get('sheet-title').textContent, '');
  assert.match(latestHtml, /class="shell-preview expanded"/);
  assert.match(latestHtml, /#&lt;1&gt;[\s\S]*#&lt;12&gt;/);
  assert.match(latestHtml, /data-shell-toggle aria-expanded="true">收合<\/button>/);

  // Subsequent poll renders preserve the expanded state.
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [shell12, shell2] });
  assert.match(list.innerHTML, /class="shell-preview expanded"/);

  // Clicking again collapses back to 3 lines.
  list.listeners.click({
    target: {
      closest: sel => sel === '.card[data-key]' ? cardNode : null,
    },
  });
  assert.doesNotMatch(latestHtml, /class="shell-preview expanded"/);
  assert.doesNotMatch(latestHtml, /#&lt;9&gt;/);
  assert.match(latestHtml, /data-shell-toggle aria-expanded="false">展開 12 行<\/button>/);
});

test('desktop and tablet layouts use adaptive responsive multi-column grid with measure boundaries', () => {
  const fs = require('fs');
  const path = require('path');
  const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');

  // Multi-column grid rules are defined at clean breakpoints
  assert.match(html, /@media \(min-width: 768px\)/);
  assert.match(html, /@media \(min-width: 1200px\)/);
  assert.match(html, /@media \(min-width: 1600px\)/);

  assert.match(html, /main\.list,\s*\.later-cards \{[^}]*display: flex;\s*flex-direction: column;\s*gap: 8px;/);
  assert.match(html, /main\.list,\s*\.later-cards,\s*\.skel-list \{[^}]*display: grid;\s*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\);\s*gap: 12px;/);
  assert.match(html, /main\.list,\s*\.later-cards,\s*\.skel-list \{[^}]*grid-template-columns: repeat\(3, minmax\(0, 1fr\)\);\s*gap: 14px;/);
  assert.match(html, /main\.list,\s*\.later-cards,\s*\.skel-list \{[^}]*grid-template-columns: repeat\(4, minmax\(0, 1fr\)\);\s*gap: 16px;/);

  // Section titles, skeleton section, and later groups span full width
  assert.match(html, /\.section,\s*\.skel-section,\s*\.later-group \{[^}]*grid-column: 1 \/ -1;/);

  // Sheet dialog has an independent max width so it does not overstretch on wide monitors
  assert.match(html, /--sheet-max: 44rem;/);
  assert.match(html, /\.sheet \{[^}]*width: min\(100%, var\(--sheet-max\)\);/);

  // Cards specify min-width: 0 to prevent content overflows inside CSS grid items
  assert.match(html, /\.card \{[^}]*min-width: 0;/);
});

test('font size controls increase, decrease, reset and persist scale', () => {
  const stored = new Map();
  const localStorage = {
    getItem: key => (stored.has(key) ? stored.get(key) : null),
    setItem: (key, val) => stored.set(key, String(val)),
    removeItem: key => stored.delete(key),
  };
  let appliedScale = '';
  const doc = {
    documentElement: {
      style: {
        setProperty: (prop, val) => { if (prop === '--font-scale') appliedScale = val; },
        removeProperty: prop => { if (prop === '--font-scale') appliedScale = ''; },
      },
    },
  };
  const ui = dashboard({ document: doc, globals: { localStorage } });
  const dec = ui.elements.get('font-dec');
  const inc = ui.elements.get('font-inc');
  const reset = ui.elements.get('font-reset');

  assert.equal(dec.disabled, false);
  assert.equal(inc.disabled, false);
  assert.equal(appliedScale, '');

  // Increase font size: 1.0 -> 1.1
  inc.listeners.click();
  assert.equal(appliedScale, '1.1');
  assert.equal(stored.get('tmux-attn-font-scale'), '1.1');
  assert.match(reset.title, /110%/);

  // Increase again: 1.1 -> 1.2
  inc.listeners.click();
  assert.equal(appliedScale, '1.2');

  // Reset font size
  reset.listeners.click();
  assert.equal(appliedScale, '');
  assert.equal(stored.has('tmux-attn-font-scale'), false);
  assert.match(reset.title, /100%/);

  // Decrease font size: 1.0 -> 0.9 -> 0.8 (min)
  dec.listeners.click();
  assert.equal(appliedScale, '0.9');
  dec.listeners.click();
  assert.equal(appliedScale, '0.8');
  assert.equal(dec.disabled, true);

  // Reload restores saved scale
  stored.set('tmux-attn-font-scale', '1.3');
  let restoredScale = '';
  const doc2 = {
    documentElement: {
      style: {
        setProperty: (prop, val) => { if (prop === '--font-scale') restoredScale = val; },
        removeProperty: prop => { if (prop === '--font-scale') restoredScale = ''; },
      },
    },
  };
  dashboard({ document: doc2, globals: { localStorage } });
  assert.equal(restoredScale, '1.3');
});

test('untracked shell cards take a one-line input that posts to /api/send and keeps its draft across polls', async () => {
  const shellAgent = { ...agent('lab', 'SHELL', false), pane: '%9', pid: '9', project: 'plain-shell',
    preview: { users: [], agent: '', lines: ['$ ls'] } };
  const requests = [];
  const ui = dashboard({ fetchRequest: async (url, options) => {
    requests.push({ url, body: JSON.parse(options.body) });
    return { ok: true, json: async () => ({ ok: true }) };
  } });
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [shellAgent] });
  const list = ui.elements.get('list');
  assert.match(list.innerHTML, /<form class="shell-input" data-shell-input>[\s\S]*data-shell-field[\s\S]*placeholder="輸入指令/);

  const key = 'lab|%9|9';
  const field = { value: 'echo hi', closest: sel => sel === '[data-shell-field]' ? field : { dataset: { key } } };
  list.listeners.input({ target: field });
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [shellAgent] });
  assert.match(list.innerHTML, /value="echo hi"/);

  // Submitting the form posts the draft to the pane's own host.
  let prevented = false;
  const card = { dataset: { key } };
  const form = { closest: () => card };
  await list.listeners.submit({
    preventDefault() { prevented = true; },
    target: { closest: sel => sel === '[data-shell-input]' ? form : null },
  });
  assert.ok(prevented);
  assert.deepEqual(requests, [{ url: '/api/send',
    body: { host: 'lab', pane: '%9', pid: '9', text: 'echo hi', submit: true, images: [] } }]);
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [shellAgent] });
  assert.doesNotMatch(list.innerHTML, /value="echo hi"/);
});

function serverInfo(overrides = {}) {
  return {
    ok: true, host: 'workstation', version: '1b3a8a0d2e8d', started_version: '1b3a8a0d2e8d', fleet_only: false,
    bind: '0.0.0.0', port: 7788, peers: [], peers_path: '/home/dev/.config/tmux-attn/peers.json',
    tailscale_url: 'http://100.64.0.10:7788', ...overrides,
  };
}

function infoDashboard(info, { location, navigator, fetchRequest } = {}) {
  const calls = [];
  const ui = dashboard({
    allowInfoFetch: true,
    window: { location: location || { hash: '', hostname: '100.64.0.10', origin: 'http://100.64.0.10:7788' } },
    navigator,
    fetchRequest: fetchRequest || (async (url) => { calls.push(url); return response(info); }),
  });
  // The fake DOM does not read the HTML `hidden` attribute, so start in the state index.html declares.
  ui.elements.get('settings-overlay').hidden = true;
  ui.elements.get('settings-toggle').setAttribute('aria-expanded', 'false');
  return { ui, calls };
}

// Opens Settings, then picks a section the way a tap on its tab does.
function openSettingsSection(ui, section = 'general') {
  ui.elements.get('settings-toggle').listeners.click();
  if (section !== 'general') {
    ui.elements.get('settings-nav').listeners.click({ target: { closest: () => ({ dataset: { settingsTab: section } }) } });
  }
}

async function openInfo(ui) {
  openSettingsSection(ui, 'server');
  for (let i = 0; i < 8; i++) await settle();
}

function typeName(ui, value) {
  const input = ui.elements.get('info-peer-name');
  input.value = value;
  input.listeners.input();
}

test('settings starts closed, reads server facts on boot, and lists peers', async () => {
  const { ui, calls } = infoDashboard(serverInfo({
    peers: [{ name: 'work-mac', url: 'http://100.1.2.3:7788' }],
  }));
  for (let i = 0; i < 8; i++) await settle();
  assert.equal(ui.elements.get('settings-overlay').hidden, true);
  assert.equal(ui.elements.get('settings-toggle').getAttribute('aria-expanded'), 'false');
  assert.deepEqual(calls, ['/api/info']);
  assert.equal(ui.elements.get('info-host').textContent, 'workstation');
  assert.equal(ui.elements.get('info-version').textContent, '1b3a8a0');
  assert.equal(ui.elements.get('info-mode').textContent, '多機 server');
  assert.equal(ui.elements.get('info-peers-count').textContent, '1 台');
  assert.match(ui.elements.get('info-peers').innerHTML, /work-mac<\/strong><span>http:\/\/100\.1\.2\.3:7788/);
  assert.equal(ui.elements.get('info-bind').textContent, '0.0.0.0:7788');
});

test('the gear opens Settings on 一般 and a tab shows exactly one pane', () => {
  const { ui } = infoDashboard(serverInfo());
  openSettingsSection(ui);
  assert.equal(ui.elements.get('settings-overlay').hidden, false);
  assert.equal(ui.elements.get('settings-toggle').getAttribute('aria-expanded'), 'true');
  const panes = () => ['general', 'replies', 'usage', 'server'].filter(id => !ui.elements.get('settings-pane-' + id).hidden);
  assert.deepEqual(panes(), ['general']);
  ui.elements.get('settings-nav').listeners.click({ target: { closest: () => ({ dataset: { settingsTab: 'usage' } }) } });
  assert.deepEqual(panes(), ['usage']);
  assert.equal(ui.elements.get('settings-tab-usage').getAttribute('aria-selected'), 'true');
  assert.equal(ui.elements.get('settings-tab-usage').getAttribute('tabindex'), '0');
  assert.equal(ui.elements.get('settings-tab-general').getAttribute('aria-selected'), 'false');
  assert.equal(ui.elements.get('settings-tab-general').getAttribute('tabindex'), '-1');
  ui.elements.get('settings-nav').listeners.click({ target: { closest: () => null } });
  assert.deepEqual(panes(), ['usage'], 'a tap outside any tab changes nothing');
});

test('arrow keys, Home and End move between settings tabs and wrap around', () => {
  const { ui } = infoDashboard(serverInfo());
  openSettingsSection(ui);
  const press = key => {
    const event = { key, prevented: false, preventDefault() { this.prevented = true; } };
    ui.elements.get('settings-nav').listeners.keydown(event);
    return event;
  };
  const selected = () => ['general', 'replies', 'usage', 'server']
    .find(id => ui.elements.get('settings-tab-' + id).getAttribute('aria-selected') === 'true');
  assert.equal(press('ArrowDown').prevented, true);
  assert.equal(selected(), 'replies');
  press('ArrowRight');
  assert.equal(selected(), 'usage');
  press('End');
  assert.equal(selected(), 'server');
  press('ArrowDown');
  assert.equal(selected(), 'general', 'wraps past the last tab');
  press('ArrowUp');
  assert.equal(selected(), 'server', 'wraps before the first tab');
  press('Home');
  assert.equal(selected(), 'general');
  assert.equal(press('a').prevented, false, 'other keys are left alone');
});

test('Settings closes with ✕, Escape or the backdrop but not from a click inside the panel', () => {
  const { ui } = infoDashboard(serverInfo());
  const overlay = ui.elements.get('settings-overlay');
  openSettingsSection(ui);
  ui.elements.get('settings-close').listeners.click();
  assert.equal(overlay.hidden, true);
  assert.equal(ui.elements.get('settings-toggle').getAttribute('aria-expanded'), 'false');

  openSettingsSection(ui);
  ui.document.listeners.keydown({ key: 'Escape' });
  assert.equal(overlay.hidden, true);

  openSettingsSection(ui);
  overlay.listeners.click({ target: ui.elements.get('settings-panel') });
  assert.equal(overlay.hidden, false, 'a click inside the panel keeps it open');
  overlay.listeners.click({ target: overlay });
  assert.equal(overlay.hidden, true);
});

test('connect command points the client at this server and at its own Tailscale address', async () => {
  const { ui } = infoDashboard(serverInfo());
  await openInfo(ui);
  assert.equal(ui.elements.get('info-url').textContent, 'http://100.64.0.10:7788');
  const cmd = ui.elements.get('info-cmd').textContent;
  assert.equal(cmd, `curl -fsSL https://raw.githubusercontent.com/cubrady/tmux-attn/main/install.sh | PEER_NAME='<name>' LOCAL_FEED_URL="http://$(tailscale ip -4):7788" SERVER_URL='http://100.64.0.10:7788' SERVER_TOKEN="$TMUX_ATTN_SERVER_TOKEN" sh`);
  assert.equal(ui.elements.get('info-cmd-copy').disabled, true, 'no copy until the client has a name');
  assert.equal(ui.elements.get('info-url-copy').disabled, false);
});

test('copy unlocks only for a shell-safe client name and copies the exact command', async () => {
  const copied = [];
  const { ui } = infoDashboard(serverInfo(), { navigator: { clipboard: { writeText: async (text) => { copied.push(text); } } } });
  await openInfo(ui);
  const copy = ui.elements.get('info-cmd-copy');
  for (const bad of ["work mac", "a'b", 'x$(id)', '']) {
    typeName(ui, bad);
    assert.equal(copy.disabled, true, `rejects ${JSON.stringify(bad)}`);
  }
  typeName(ui, '工作機-1.mac');
  assert.equal(copy.disabled, false);
  ui.elements.get('info-panel').listeners.click({ target: { closest: () => copy } });
  for (let i = 0; i < 4; i++) await settle();
  assert.deepEqual(copied, ["curl -fsSL https://raw.githubusercontent.com/cubrady/tmux-attn/main/install.sh | PEER_NAME='工作機-1.mac' LOCAL_FEED_URL=\"http://$(tailscale ip -4):7788\" SERVER_URL='http://100.64.0.10:7788' SERVER_TOKEN=\"$TMUX_ATTN_SERVER_TOKEN\" sh"]);
  assert.equal(copy.textContent, '已複製');
});

test('on loopback the address comes from the server, and nothing is copyable without one', async () => {
  const loopback = { hash: '', hostname: 'localhost', origin: 'http://localhost:7788' };
  const { ui } = infoDashboard(serverInfo({ tailscale_url: '' }), { location: loopback });
  await openInfo(ui);
  assert.equal(ui.elements.get('info-url').textContent, '找不到 Tailscale 位址');
  assert.equal(ui.elements.get('info-url-copy').disabled, true);
  typeName(ui, 'laptop');
  assert.equal(ui.elements.get('info-cmd-copy').disabled, true);
  assert.match(ui.elements.get('info-cmd').textContent, /SERVER_URL='http:\/\/<server>:7788'/);

  const withTs = infoDashboard(serverInfo({ tailscale_url: 'http://100.5.6.7:7788' }), { location: loopback });
  await openInfo(withTs.ui);
  assert.equal(withTs.ui.elements.get('info-url').textContent, 'http://100.5.6.7:7788');
});

test('a failed first load says so instead of showing a made-up address', async () => {
  const loopback = { hash: '', hostname: 'localhost', origin: 'http://localhost:7788' };
  const { ui } = infoDashboard(null, { location: loopback, fetchRequest: async () => { throw new TypeError('offline'); } });
  for (let i = 0; i < 8; i++) await settle();
  assert.equal(ui.elements.get('info-url').textContent, '無法取得 server 資訊');
  assert.equal(ui.elements.get('info-host').textContent, '');
});

test('a version changed on disk but not in the running process raises the dot and the restart note', async () => {
  const stale = infoDashboard(serverInfo({ version: 'aaaaaaaaaaaa', started_version: 'bbbbbbbbbbbb' }));
  for (let i = 0; i < 8; i++) await settle();
  assert.equal(stale.ui.elements.get('info-dot').hidden, false);
  assert.equal(stale.ui.elements.get('info-stale').hidden, false);
  assert.equal(stale.ui.elements.get('settings-dot').hidden, false);
  assert.match(stale.ui.elements.get('settings-toggle').getAttribute('aria-label'), /需要重啟/);

  const fresh = infoDashboard(serverInfo());
  for (let i = 0; i < 8; i++) await settle();
  assert.equal(fresh.ui.elements.get('info-dot').hidden, true);
  assert.equal(fresh.ui.elements.get('settings-dot').hidden, true);
  assert.equal(fresh.ui.elements.get('settings-toggle').getAttribute('aria-label'), '設定');
  assert.equal(fresh.ui.elements.get('info-stale').hidden, true);
});

test('Antigravity (agy) renders its CLI icon badge inside a project view', () => {
  const ui = dashboard();
  ui.render({ agents: [filterSession('agy', 'work', 'RUNNING', { project: 'Tmux' })] });
  pickProject(ui, 'tmux');
  assert.match(ui.elements.get('list').innerHTML,
    /class="cli sm agy"[^>]*>.*?src="\/icons\/agy\.svg"/);

});


test('homepage usage renders Antigravity quota, icon and model buckets in a project view', async () => {
  const calls = [];
  const ui = dashboard({ allowUsageFetch: true, fetchRequest: async url => {
    calls.push(url);
    return { ok: true, json: async () => ({ ok: true, providers: ['antigravity'], accounts: [{
      provider: 'antigravity', label: 'Antigravity', windows: [{
        key: 'argon-weekly', label: 'Gemini 4 Argon weekly', shortLabel: '週',
        usedPercent: 38, windowMinutes: 10080,
      }],
    }] }) };
  } });
  ui.render({ hosts: [{ name: 'work', ok: true }], agents: [filterSession('agy', 'work', 'IDLE')] });
  await new Promise(r => setImmediate(r));
  pickProject(ui, 'work-agy');
  const html = ui.elements.get('agent-usage').innerHTML;
  assert.match(html, /data-usage-provider="antigravity"/);
  assert.match(html, /\/icons\/agy.svg/);
  assert.match(html, /Gemini 4 Argon weekly/);
  assert.match(html, /剩 62%/);
  assert.ok(calls.some(url => url.includes('antigravity')));
});


test('project icons use only known host-provided types and leave unknown projects blank', () => {
  const { context } = dashboard();
  for (const type of ['android', 'react', 'nextjs', 'vue', 'nuxt', 'svelte', 'angular', 'flutter', 'react-native', 'python', 'cli', 'rust', 'go']) {
    const html = context.projectIconHtml({ project_technology: type });
    assert.ok(html.includes(`/icons/project-${type}.svg`));
    assert.ok(html.includes('class="project-icon"'));
    assert.ok(html.includes(`data-project-type="${type}"`));
    assert.ok(readFileSync(join(__dirname, `../web/icons/project-${type}.svg`), 'utf8').includes('<svg'));
  }
  for (const type of [undefined, null, {}, [], { toString: 'android' }, '', 'unknown', 'constructor', '__proto__', '../../bad', '<script>']) {
    assert.equal(context.projectIconHtml({ project_technology: type }), '');
  }
  const html = context.cardHtml({ ...agent('local', 'RUNNING'), project: 'demo', project_technology: 'android' });
  assert.ok(html.indexOf('project-android.svg') < html.indexOf('class="card-title"'));
});


test('directories and missing example paths have no file controls without source validation', () => {
  const ui = dashboard();
  const text = '專案 `/Users/dev/proj/tmux-attn-starter`，範例 `/Users/dev/report.md`';
  assert.equal(ui.context.outputFilesHtml(text, agent('peer', 'DONE')), '');
  assert.equal(ui.context.outputFilesHtml(text, agent('peer', 'DONE'), []), '');
  const valid = ui.context.outputFilesHtml(text, agent('peer', 'DONE'), ['/Users/dev/report.md']);
  assert.ok(valid.includes('/api/output-preview?'));
  assert.ok(!valid.includes('tmux-attn-starter</span>'));
  assert.ok(valid.includes('/api/output-file?'));
});

test('Markdown and structured text preview routes retain raw download endpoints', () => {
  const ui = markdownLinkDashboard();
  const current = agent('peer', 'IDLE');
  const text = '[報告](/home/dev/report.md)';
  assert.ok(ui.context.renderMarkdown(text, { agent: current, text }).includes('/api/output-preview?'));
  for (const suffix of ['md', 'markdown', 'json', 'csv', 'py', 'txt', 'cjs', 'mjs']) {
    const filename = `file.${suffix}`;
    const path = `/home/dev/${filename}`;
    const html = ui.context.readerBodyHtml(`\`${path}\``, { output_files: [path] }, { ...current, role: 'agent' });
    assert.ok(html.includes('/api/output-preview?'));
    assert.ok(html.includes('/api/output-file?'));
    assert.ok(html.includes('檔案（1）'));
    assert.match(html, /class="output-file-name" href="\/api\/output-preview\?/);
    assert.ok(html.includes(`&amp;download=1" aria-label="下載 ${filename}"`));
  }
});

test('new work selects last project agent and shares homepage quota on a remote host', async () => {
  const calls = [];
  const observed = Date.now() / 1000;
  const ui = dashboard(async (url, options) => {
    calls.push([url, options]);
    if (url.startsWith('/api/work-options')) return {ok:true,json:async()=>({ok:true,host:'peer',default_agent:'codex',sessions:[{id:'$1',name:'main',attached:1,windows:2}],default_session:'$1',projects:[{path:'/project',agent:'claude',last_used:5,pinned:false}],agents:[{id:'codex',label:'Codex',available:true},{id:'claude',label:'Claude',available:true},{id:'pi',label:'Pi',available:false}]})};
    return {ok:true,json:async()=>({ok:true,host:'local',accounts:[{provider:'claude',observed_at:observed,windows:[{label:'Weekly',usedPercent:32}]}]})};
  });
  ui.renderUsage({host:'local',accounts:[{provider:'claude',observed_at:observed-60,windows:[{label:'Old sample',usedPercent:99}]}]});
  vm.runInContext("workOpen=true;document.getElementById('work-host').value='peer';document.getElementById('work-path').value='/project'",ui.context);
  await ui.context.loadWorkOptions();
  assert.equal(vm.runInContext('workAgent',ui.context),'claude');
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 68%/);
  assert.doesNotMatch(ui.elements.get('work-agents').innerHTML,/Old sample/);
  assert.doesNotMatch(ui.elements.get('work-agents').innerHTML,/未安裝|data-work-agent="pi"/);
  assert.ok(calls.filter(([url])=>url.startsWith('/api/work-options')).every(([url])=>url.includes('host=peer')));
  assert.ok(calls.filter(([url])=>url.startsWith('/api/work-usage')).every(([url])=>url.includes('host=local')));
});

test('new work rejects obsolete host responses and unknown quota is explicit', async () => {
  let finish;
  const ui = dashboard(url => url.startsWith('/api/work-options') ? new Promise(resolve => {finish=resolve}) : Promise.resolve({ok:true,json:async()=>({ok:true,accounts:[]})}));
  vm.runInContext("workOpen=true;document.getElementById('work-host').value='old'",ui.context);
  const pending=ui.context.loadWorkOptions();
  vm.runInContext("workSequence++;workAgent='new-host-agent'",ui.context);
  finish({ok:true,json:async()=>({ok:true,default_agent:'old-agent',agents:[{id:'old-agent',available:true}],projects:[]})});
  await pending;
  assert.equal(vm.runInContext('workAgent',ui.context),'new-host-agent');
  vm.runInContext('workUsageLoading=false',ui.context);
  assert.equal(ui.context.workQuotaText('pi'),'未提供用量');
});

test('successful new work prevents a second tap and timeout retry keeps request id', async () => {
  const requests=[];
  let fail=true;
  const ui=dashboard(async (url,options)=>{
    requests.push(JSON.parse(options.body));
    if(fail) throw new Error('timeout');
    return {ok:true,json:async()=>({ok:true,host:'peer',session:'work-demo',pane:'%900',pid:'900'})};
  });
  vm.runInContext("workOpen=true;workAgent='codex';workOptions={sessions:[{id:'$1',name:'main'}],projects:[],agents:[{id:'codex',available:true}]};document.getElementById('work-session').value='$1';document.getElementById('work-host').value='peer';document.getElementById('work-path').value='/project';renderWorkAgents()",ui.context);
  await ui.context.startWork({preventDefault(){}});
  assert.match(ui.elements.get('work-progress-message').textContent,/timeout/);
  fail=false;
  await ui.context.startWork({preventDefault(){}});
  await ui.context.startWork({preventDefault(){}});
  assert.equal(requests.length,2);
  assert.equal(requests[0].session,'$1');
  assert.equal(requests[0].request_id,requests[1].request_id);
  assert.equal(ui.elements.get('work-submit').disabled,true);
});


test('new work locks the dialog until registered agent arrives and shows slow waiting', async () => {
  let complete, onWait;
  const ui = dashboard({ fetchRequest: () => new Promise(resolve => { complete = resolve; }), globals: {setTimeout: fn => {onWait=fn; return 1;}} });
  vm.runInContext("workOpen=true;workAgent='codex';workOptions={sessions:[{id:'$1',name:'main'}],projects:[],agents:[{id:'codex',available:true}]};document.getElementById('work-session').value='$1';document.getElementById('work-path').value='/project';renderWorkAgents()",ui.context);
  const pending=ui.context.startWork({preventDefault(){}});
  assert.equal(ui.elements.get('work-form').hidden,true);
  assert.equal(ui.elements.get('work-progress').dataset.stage,'creating');
  assert.equal(ui.elements.get('work-close').disabled,true);
  ui.context.closeWork();
  assert.equal(vm.runInContext('workOpen',ui.context),true);
  complete({ok:true,json:async()=>({ok:true,host:'peer',session:'work-test',pane:'%9',pid:'9'})});
  await pending;
  assert.equal(ui.elements.get('work-progress').dataset.stage,'waiting');
  assert.equal(ui.elements.get('work-close').disabled,true);
  assert.equal(ui.elements.get('work-background').hidden,false);
  assert.equal(ui.elements.get('work-step-session').dataset.state,'done');
  onWait();
  assert.equal(ui.elements.get('work-progress').dataset.stage,'slow');
  vm.runInContext("latestAgents=[{host:'other',pane:'%9',pid:'9',tracked:true}]",ui.context);
  assert.equal(ui.context.focusStartedWork(),false);
  vm.runInContext("latestAgents=[{host:'peer',pane:'%9',pid:'9',tracked:false}]",ui.context);
  assert.equal(ui.context.focusStartedWork(),false);
  vm.runInContext("latestAgents=[{host:'peer',pane:'%9',pid:'9',tracked:true}];openSheet=function(a){globalThis.openedAgent=a}",ui.context);
  assert.equal(ui.context.focusStartedWork(),true);
  assert.equal(vm.runInContext('workOpen',ui.context),false);
  assert.equal(vm.runInContext('openedAgent.host',ui.context),'peer');
  assert.equal(ui.elements.get('work-host').disabled,false);
});

test('new work re-reads the launch host until the started agent is tracked', async () => {
  let ready = false;
  const reads = [];
  const ui = dashboard({
    allowFleetFetch: true,
    globals: { setTimeout: (fn, ms) => { if ((ms || 0) < 15000) setTimeout(fn, Math.min(ms || 0, 20)); return 1; } },
    fetchRequest: async url => {
      reads.push(url);
      if (url === '/api/work/start') return response({ ok: true, host: 'peer', pane: '%9', pid: '9' });
      if (url === '/api/fleet/plan') return response({ ok: true, hosts: [{ name: 'peer' }], version: 'v' });
      if (String(url).startsWith('/api/fleet/host')) {
        return response({
          ok: true, version: 'v',
          hosts: [{ name: 'peer', ok: true }],
          agents: ready ? [{ host: 'peer', pane: '%9', pid: '9', tracked: true, state: 'IDLE' }] : [],
          summary: {},
        });
      }
      return response({ ok: true, accounts: [] });
    },
  });
  vm.runInContext("workOpen=true;workAgent='codex';workOptions={sessions:[{id:'$1',name:'main'}],projects:[],agents:[{id:'codex',available:true}]};document.getElementById('work-session').value='$1';document.getElementById('work-host').value='peer';document.getElementById('work-path').value='/project';renderWorkAgents();openSheet=function(a){globalThis.openedAgent=a}", ui.context);
  while (vm.runInContext('refreshInFlight', ui.context)) await new Promise(resolve => setImmediate(resolve));
  const readsBeforeStart = reads.length;
  await ui.context.startWork({ preventDefault() {} });
  assert.equal(ui.elements.get('work-progress').dataset.stage, 'waiting');
  assert.equal(vm.runInContext('workOpen', ui.context), true);
  await new Promise(resolve => setTimeout(resolve, 40));
  assert.equal(vm.runInContext('workOpen', ui.context), true, 'dialog stays open while the started pane is absent');
  ready = true;
  const started = Date.now();
  const deadline = Date.now() + 800;
  while (vm.runInContext('workOpen', ui.context) && Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  assert.equal(vm.runInContext('workOpen', ui.context), false, 'started agent must open without waiting for the 20s poll');
  assert.ok(Date.now() - started < 1000, 'detection stayed under one second after the agent was ready');
  assert.equal(vm.runInContext('openedAgent.pane', ui.context), '%9');
  assert.ok(reads.slice(readsBeforeStart).some(url => String(url).startsWith('/api/fleet/host?name=peer')), 'launch host was re-read after start');
});

test('returning to list cancels pending automatic navigation and restores form', async () => {
  const ui=dashboard(async()=>({ok:true,json:async()=>({ok:true,host:'peer',session:'work-test',pane:'%9',pid:'9'})}));
  vm.runInContext("workOpen=true;workAgent='codex';workOptions={sessions:[{id:'$1',name:'main'}],projects:[],agents:[{id:'codex',available:true}]};document.getElementById('work-session').value='$1';document.getElementById('work-path').value='/project';renderWorkAgents()",ui.context);
  await ui.context.startWork({preventDefault(){}});
  ui.elements.get('work-background').listeners.click();
  assert.equal(vm.runInContext('workLaunchTarget',ui.context),null);
  assert.equal(vm.runInContext('workBusy',ui.context),false);
  assert.equal(ui.elements.get('work-overlay').hidden,true);
  assert.equal(ui.elements.get('work-path').disabled,false);
  assert.equal(ui.elements.get('work-form').hidden,false);
});

test('new work requires an existing session and defaults to the selected host session', async () => {
  let sessions=[];
  const ui=dashboard(async url=>({ok:true,json:async()=>url.startsWith('/api/work-options') ? {ok:true,projects:[],agents:[{id:'codex',available:true}],sessions,default_session:'$2',default_agent:'codex'} : {ok:true,accounts:[]}}));
  vm.runInContext("workOpen=true;document.getElementById('work-path').value='/project'",ui.context);
  await ui.context.loadWorkOptions();
  assert.equal(ui.elements.get('work-submit').disabled,true);
  assert.equal(ui.elements.get('work-session').disabled,true);
  assert.match(ui.elements.get('work-status').textContent,/請先.*tmux session/);
  sessions=[{id:'$1',name:'one',attached:0},{id:'$2',name:'two',attached:1}];
  await ui.context.loadWorkOptions();
  assert.equal(ui.elements.get('work-session').value,'$2');
  assert.equal(ui.elements.get('work-session').disabled,false);
  assert.equal(ui.elements.get('work-submit').disabled,false);
  assert.match(ui.elements.get('work-session').innerHTML,/two · 使用中/);
});

test('new work immediately reuses homepage quota and historical options without another quota request', async () => {
  const calls=[]; let finish;
  const data={ok:true,host:'local',sessions:[{id:'$1',name:'main'}],default_session:'$1',projects:[],agents:[{id:'codex',available:true}],default_agent:'codex',launch_presets:[{id:'preset-full',agent:'codex',label:'codex-full',count:42}],default_launch_preset:'preset-full'};
  const ui=dashboard(url=>{calls.push(url); return new Promise(resolve=>{finish=resolve});});
  ui.renderUsage({ok:true,host:'local',provider_status:{codex:{state:'ready'},claude:{state:'unavailable'},cursor:{state:'unavailable'},antigravity:{state:'unavailable'}},providers:['codex','claude','cursor','antigravity'],accounts:[{provider:'codex',windows:[{label:'Weekly',usedPercent:20}]}]});
  vm.runInContext("workOpen=true;document.getElementById('work-host').value='local';document.getElementById('work-path').value='/project'",ui.context);
  ui.context.workOptionsCacheSeed=data;
  vm.runInContext("workOptionsCache.set('local',workOptionsCacheSeed)",ui.context);
  const pending=ui.context.loadWorkOptions();
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 80%/);
  assert.match(ui.elements.get('work-launch').innerHTML,/codex-full/);
  assert.equal(ui.elements.get('work-launch').value,'preset-full');
  assert.equal(ui.elements.get('work-submit').disabled,true);
  assert.equal(calls.some(url=>url.startsWith('/api/work-usage')),false);
  finish({ok:true,json:async()=>data}); await pending;
  assert.equal(ui.elements.get('work-submit').disabled,false);
});

test('quota refresh failure retains cached data and never reuses another host quota', async () => {
  const ui=dashboard(async()=>{throw new Error('offline')});
  ui.context.cacheWorkUsage({host:'one',providers:['codex'],accounts:[{provider:'codex',windows:[{label:'Weekly',usedPercent:20}]}]});
  vm.runInContext("workUsageCache.get('one').stamps.codex=1",ui.context);
  await ui.context.loadWorkUsage('one');
  assert.equal(ui.context.cachedWorkAccounts('one')[0].windows[0].usedPercent,20);
  assert.equal(ui.context.cachedWorkAccounts('one')[0].stale,true);
  assert.equal(ui.context.cachedWorkAccounts('two').length,0);
});

test('concurrent quota requests share a single host fetch and selected preset is sent by id', async () => {
  let finish;const calls=[];
  const ui=dashboard((url,options)=>{
    calls.push([url,options]);
    if(url.startsWith('/api/work-usage')) return new Promise(resolve=>{finish=resolve});
    return Promise.resolve({ok:true,json:async()=>({ok:true,host:'peer',pane:'%9',pid:'9'})});
  });
  const first=ui.context.loadWorkUsage('peer'), second=ui.context.loadWorkUsage('peer');
  assert.equal(calls.length,1);
  finish({json:async()=>({ok:true,host:'peer',providers:['codex'],accounts:[]})});await Promise.all([first,second]);
  vm.runInContext("workOpen=true;workAgent='codex';workOptions={sessions:[{id:'$1'}],projects:[],agents:[{id:'codex',available:true}]};document.getElementById('work-session').value='$1';document.getElementById('work-path').value='/project';document.getElementById('work-launch').value='preset-full';renderWorkAgents()",ui.context);
  await ui.context.startWork({preventDefault(){}});
  const body=JSON.parse(calls.find(([url])=>url==='/api/work/start')[1].body);
  assert.equal(body.launch_preset,'preset-full');
  assert.equal('argv' in body,false);
});

test('editing project path preserves an explicitly selected launch profile and saved base command', () => {
  const ui=dashboard();
  vm.runInContext("workAgent='codex';workLaunchTouched=true;workOptions={projects:[],agents:[{id:'codex',available:true}],launch_presets:[{id:'one',agent:'codex',label:'full'},{id:'two',agent:'codex',label:'profile'}]};document.getElementById('work-launch').value='two';document.getElementById('work-path').value='/project'",ui.context);
  ui.elements.get('work-path').listeners.input();
  assert.equal(ui.elements.get('work-launch').value,'two');
  vm.runInContext("workLaunchTouched=false;workOptions.projects=[{path:'/project',agent:'codex',launch_preset:''}];renderWorkLaunches(null)",ui.context);
  assert.equal(ui.elements.get('work-launch').value,'');
});

test('submitting a keyword path prompts to confirm the first matching project before launching', async () => {
  const calls = [];
  const ui = dashboard(async (url, options) => {
    calls.push([url, JSON.parse(options.body)]);
    return { ok: true, status: 200, json: async () => ({ ok: true, host: 'Brian-MBP', session: '0', pane: '%10', pid: '101' }) };
  });
  vm.runInContext(`
    workOpen = true;
    workAgent = 'agy';
    workEffort = 'high';
    workOptions = {
      sessions: [{ id: '$0', name: '0' }],
      projects: [
        { path: '/Users/dev/proj/gpt-bot', agent: 'codex', last_used: 20, pinned: false },
        { path: '/Users/dev/proj/chatgpt-ui', agent: 'claude', last_used: 10, pinned: false },
      ],
      agents: [{ id: 'agy', available: true }, { id: 'codex', available: true }],
    };
    document.getElementById('work-host').value = 'Brian-MBP';
    document.getElementById('work-session').value = '$0';
    document.getElementById('work-model').value = 'gemini-4-neon';
    document.getElementById('work-path').value = 'gpt';
    renderWorkProjects();
    renderWorkAgents();
  `, ui.context);

  await ui.context.startWork({ preventDefault() {} });
  assert.equal(calls.length, 0);
  assert.equal(vm.runInContext('workStage', ui.context), 'confirm');
  assert.equal(ui.elements.get('work-form').hidden, true);
  assert.equal(ui.elements.get('work-confirm').hidden, false);
  assert.equal(ui.elements.get('work-progress').hidden, true);
  assert.equal(ui.elements.get('work-confirm-name').textContent, 'gpt-bot');
  assert.equal(ui.elements.get('work-confirm-path').textContent, '/Users/dev/proj/gpt-bot');
  assert.match(ui.elements.get('work-confirm-note').textContent, /gpt/);
  assert.match(ui.elements.get('work-confirm-context').textContent, /Antigravity \(gemini-4-neon · high\) · Brian-MBP · 0/);

  // Cancelling via button or Escape returns to the form without losing the keyword.
  ui.elements.get('work-confirm-cancel').listeners.click();
  assert.equal(vm.runInContext('workStage', ui.context), '');
  assert.equal(ui.elements.get('work-form').hidden, false);
  assert.equal(ui.elements.get('work-confirm').hidden, true);
  assert.equal(ui.elements.get('work-path').value, 'gpt');

  await ui.context.startWork({ preventDefault() {} });
  assert.equal(vm.runInContext('workStage', ui.context), 'confirm');
  ui.document.listeners.keydown({ key: 'Escape', preventDefault() {} });
  assert.equal(vm.runInContext('workOpen', ui.context), true);
  assert.equal(vm.runInContext('workStage', ui.context), '');
  assert.equal(calls.length, 0);

  // Confirming fills the recommended full path and launches with the user's selected config.
  await ui.context.startWork({ preventDefault() {} });
  await ui.elements.get('work-confirm-accept').listeners.click({ preventDefault() {} });
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/api/work/start');
  assert.equal(calls[0][1].path, '/Users/dev/proj/gpt-bot');
  assert.equal(calls[0][1].agent, 'agy');
  assert.equal(calls[0][1].model, 'gemini-4-neon');
  assert.equal(calls[0][1].effort, 'high');
  assert.equal(ui.elements.get('work-path').value, '/Users/dev/proj/gpt-bot');
});

test('submitting an unmatched keyword explains why and never calls /api/work/start; tilde paths submit directly', async () => {
  const calls = [];
  const ui = dashboard(async (url, options) => {
    calls.push([url, JSON.parse(options.body)]);
    return { ok: true, status: 200, json: async () => ({ ok: true, host: 'local', session: '0', pane: '%11', pid: '102' }) };
  });
  vm.runInContext(`
    workOpen = true;
    workAgent = 'codex';
    workOptions = {
      sessions: [{ id: '$0', name: '0' }],
      projects: [{ path: '/Users/dev/proj/alpha', agent: 'codex', last_used: 10, pinned: false }],
      agents: [{ id: 'codex', available: true }],
    };
    document.getElementById('work-session').value = '$0';
    document.getElementById('work-path').value = 'nomatch';
    renderWorkAgents();
  `, ui.context);

  await ui.context.startWork({ preventDefault() {} });
  assert.equal(calls.length, 0);
  assert.equal(vm.runInContext('workStage', ui.context), '');
  assert.equal(ui.elements.get('work-form').hidden, false);
  assert.match(ui.elements.get('work-status').textContent, /找不到符合「nomatch」/);

  ui.elements.get('work-path').value = '~/proj/demo';
  ui.elements.get('work-path').listeners.input();
  assert.equal(ui.elements.get('work-status').textContent, '');
  await ui.context.startWork({ preventDefault() {} });
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].path, '~/proj/demo');
});

test('HTTP 400 validation error from /api/work/start hides retry and prompts returning to settings', async () => {
  const ui = dashboard(async () => ({
    ok: false,
    status: 400,
    json: async () => ({ ok: false, error: 'Project directory does not exist or cannot be opened' }),
  }));
  vm.runInContext(`
    workOpen = true;
    workAgent = 'codex';
    workOptions = { sessions: [{ id: '$0', name: '0' }], projects: [], agents: [{ id: 'codex', available: true }] };
    document.getElementById('work-session').value = '$0';
    document.getElementById('work-path').value = '/missing/dir';
    renderWorkAgents();
  `, ui.context);

  await ui.context.startWork({ preventDefault() {} });
  assert.equal(ui.elements.get('work-progress').dataset.stage, 'error');
  assert.equal(ui.elements.get('work-retry').hidden, true);
  assert.equal(ui.elements.get('work-edit').hidden, false);
  assert.match(ui.elements.get('work-progress-message').textContent, /請返回設定檢查後再試/);
  assert.doesNotMatch(ui.elements.get('work-progress-message').textContent, /不會重複建立/);
  ui.elements.get('work-edit').listeners.click();
  assert.equal(ui.elements.get('work-status').textContent, '');
});

test('a partial picker usage response retains missing provider snapshots in both views', async () => {
  const ui=dashboard(async()=>({json:async()=>({ok:true,host:'local',providers:['codex','claude','cursor','antigravity'],accounts:[{provider:'cursor',observed_at:200,windows:[{label:'Month',usedPercent:72}]}]})}));
  ui.renderUsage({host:'local',providers:['codex'],accounts:[{provider:'codex',observed_at:100,windows:[{label:'Weekly',usedPercent:20}]}]});
  await ui.context.loadWorkUsage('local');
  const home=vm.runInContext("usageByProvider.get('codex')[0]",ui.context);
  const picker=ui.context.cachedWorkAccounts('local').find(a=>a.provider==='codex');
  assert.equal(home.windows[0].usedPercent,20);
  assert.equal(picker.windows[0].usedPercent,20);
  assert.equal(home.stale,true);
  assert.equal(picker.stale,true);
  assert.match(ui.elements.get('agent-usage').innerHTML,/codex/);
});

test('new picker samples update homepage and late samples cannot roll either view backward', async () => {
  const ui=dashboard(async()=>({json:async()=>({ok:true,host:'local',providers:['codex'],accounts:[{provider:'codex',observed_at:200,windows:[{label:'Weekly',usedPercent:10}]}]})}));
  ui.renderUsage({host:'local',providers:['codex'],accounts:[{provider:'codex',observed_at:100,windows:[{label:'Weekly',usedPercent:30}]}]});
  await ui.context.loadWorkUsage('local');
  assert.equal(vm.runInContext("usageByProvider.get('codex')[0].windows[0].usedPercent",ui.context),10);
  ui.renderUsage({host:'local',providers:['codex'],accounts:[{provider:'codex',observed_at:150,windows:[{label:'Weekly',usedPercent:90}]}]});
  assert.equal(vm.runInContext("usageByProvider.get('codex')[0].windows[0].usedPercent",ui.context),10);
  assert.equal(ui.context.cachedWorkAccounts('local')[0].windows[0].usedPercent,10);
  ui.context.cacheWorkUsage({host:'remote',providers:['codex'],accounts:[{provider:'codex',observed_at:300,windows:[{label:'Weekly',usedPercent:99}]}]});
  ui.context.syncHomepageUsageCache('remote');
  assert.equal(vm.runInContext("usageByProvider.get('codex')[0].windows[0].usedPercent",ui.context),10);
});

test('picker preserves homepage account and window order, all windows, and shared colors', () => {
  const ui=dashboard();
  const accounts=[{provider:'codex',account:'first',windows:[{label:'Session',shortLabel:'5h',usedPercent:0},{label:'Weekly',shortLabel:'週',usedPercent:95}]},{provider:'codex',account:'second',windows:[{label:'Session',shortLabel:'5h',usedPercent:10,pace:{willLastToReset:false}},{label:'Weekly',shortLabel:'週',usedPercent:20}]}];
  ui.context.testAccounts=accounts;vm.runInContext('workAccounts=testAccounts',ui.context);
  const html=ui.context.workQuotaHtml('codex');
  assert.equal((html.match(/role="meter"/g)||[]).length,4);
  assert.ok(html.indexOf('first')<html.indexOf('second'));
  assert.ok(html.indexOf('Session 剩 100%')<html.indexOf('Weekly 剩 5%'));
  assert.equal((html.match(/data-tone="warn"/g)||[]).length,2);
  assert.doesNotMatch(html,/>\+2 項/);
});

test('legacy empty picker cache cannot discard usable saved homepage usage', () => {
  const saved={
    'tmux-attn:usage-cache': JSON.stringify({host:'local',providers:['codex'],updated_at:100,accounts:[{provider:'codex',observed_at:100,windows:[{label:'Weekly',usedPercent:20}]}]}),
    'tmux-attn:work-usage-cache': JSON.stringify({local:{accounts:[],providers:['codex'],stamps:{codex:200000}}}),
  };
  const ui=dashboard({globals:{sessionStorage:{getItem:key=>saved[key]||null,setItem(key,value){saved[key]=value;},removeItem(){}}}});
  assert.equal(vm.runInContext("usageByProvider.get('codex')[0].windows[0].usedPercent",ui.context),20);
  assert.equal(ui.context.cachedWorkAccounts('local')[0].windows[0].usedPercent,20);
});

test('uninstalled agents are omitted and quota source states are explicit', () => {
  const ui=dashboard();
  vm.runInContext("usageHost='local';workAgent='codex';workUsageLoading=false;document.getElementById('work-host').value='local';workOptions={projects:[],sessions:[],agents:[{id:'codex',label:'Codex',available:true},{id:'pi',label:'Pi',available:true},{id:'opencode',label:'OpenCode',available:false}]}",ui.context);
  ui.context.cacheWorkUsage({host:'local',providers:['codex'],accounts:[],provider_status:{codex:{state:'refreshing',source:'none'}}});
  ui.context.renderWorkAgents();
  assert.doesNotMatch(ui.elements.get('work-agents').innerHTML,/OpenCode|未安裝/);
  assert.match(ui.elements.get('work-agents').innerHTML,/更新用量中/);
  assert.match(ui.elements.get('work-agents').innerHTML,/未提供用量/);
  ui.context.cacheWorkUsage({host:'local',providers:['codex'],accounts:[],provider_status:{codex:{state:'unavailable',source:'none'}}});
  assert.match(ui.context.workQuotaHtml('codex'),/暫時無法讀取/);
});

test('picker polls an in-flight quota source until its cached account becomes available', async () => {
  let tick;
  const ui=dashboard({fetchRequest:async()=>({json:async()=>({ok:true,host:'local',providers:['codex'],provider_status:{codex:{state:'ready',source:'codexbar-cache'}},accounts:[{provider:'codex',source:'codexbar-cache',observed_at:Date.now()/1000,windows:[{label:'Weekly',usedPercent:25}]}]})}),globals:{setTimeout:fn=>{tick=fn;return 1}}});
  vm.runInContext("usageHost='local';workOpen=true;document.getElementById('work-host').value='local';workAgent='codex';workOptions={agents:[{id:'codex',available:true}],projects:[],sessions:[]}",ui.context);
  ui.context.cacheWorkUsage({host:'local',providers:['codex'],accounts:[],provider_status:{codex:{state:'refreshing',source:'none'}}});
  ui.context.pollWorkUsage('local',0);
  assert.equal(typeof tick,'function');
  await tick();
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 75%/);
  assert.match(ui.context.workQuotaText('codex'),/CodexBar 快取/);
});

test('opening before the fleet roster loads binds the local quota cache to the resolved host', async () => {
  const ui=dashboard(async url=>({ok:true,json:async()=>url.startsWith('/api/work-options') ? {ok:true,host:'local',projects:[],sessions:[{id:'$1',name:'main'}],default_session:'$1',agents:[{id:'codex',available:true}],default_agent:'codex'} : {ok:true,host:'local',providers:['codex'],accounts:[{provider:'codex',observed_at:Date.now()/1000,source:'saved-cache',windows:[{label:'Weekly',usedPercent:20}]}],provider_status:{codex:{state:'ready',source:'saved-cache'}}}}));
  vm.runInContext("workOpen=true;document.getElementById('work-host').value=''",ui.context);
  await ui.context.loadWorkOptions();
  assert.equal(ui.elements.get('work-host').value,'local');
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 80%/);
});

test('new work defaults to the local source rather than the alphabetically first remote host', () => {
  const ui=dashboard();
  vm.runInContext("latestHosts=[{name:'a-peer',source:'peer'},{name:'z-local',source:'local'}];serverInfo={host:'z-local',fleet_only:false}",ui.context);
  ui.context.openWork();
  assert.equal(ui.elements.get('work-host').value,'z-local');
  assert.equal(ui.elements.get('work-quota-source').textContent,'首頁帳號額度');
  assert.match(ui.elements.get('work-quota-source').title,/z-local/);
});

test('switching execution hosts keeps homepage allowances and receives homepage updates', async () => {
  const calls=[];
  const ui=dashboard(async (url)=>{calls.push(url);return {ok:true,json:async()=>({ok:true,host:new URL('http://test'+url).searchParams.get('host'),projects:[],sessions:[{id:'$1',name:'main'}],default_session:'$1',agents:[{id:'codex',available:true}],default_agent:'codex'})};});
  const sample={ok:true,host:'home',providers:['codex','claude','cursor','antigravity'],accounts:[{provider:'codex',observed_at:100,windows:[{label:'Weekly',usedPercent:20}]}],provider_status:{codex:{state:'ready'},claude:{state:'unavailable'},cursor:{state:'unavailable'},antigravity:{state:'unavailable'}}};
  ui.renderUsage(sample);
  ui.context.cacheWorkUsage({host:'peer-one',providers:['codex'],accounts:[{provider:'codex',observed_at:200,windows:[{label:'Weekly',usedPercent:99}]}]});
  vm.runInContext("workOpen=true;document.getElementById('work-host').value='peer-one';document.getElementById('work-path').value='/project'",ui.context);
  await ui.context.loadWorkOptions();
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 80%/);
  vm.runInContext("document.getElementById('work-host').value='peer-two'",ui.context);
  await ui.context.loadWorkOptions();
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 80%/);
  ui.renderUsage({...sample,accounts:[{provider:'codex',observed_at:300,windows:[{label:'Weekly',usedPercent:35}]}]});
  assert.match(ui.elements.get('work-agents').innerHTML,/Weekly 剩 65%/);
  assert.equal(ui.elements.get('work-host').value,'peer-two');
  assert.equal(calls.some(url=>url.startsWith('/api/work-usage')),false);
});

test('manual quota refresh on a remote execution host refreshes the homepage source', async () => {
  const calls=[];
  const ui=dashboard(async url=>{calls.push(url);return {json:async()=>({ok:true,host:'home',providers:['codex'],accounts:[{provider:'codex',observed_at:100,windows:[{label:'Weekly',usedPercent:20}]}],provider_status:{codex:{state:'ready'}}})};});
  vm.runInContext("usageHost='home';workOpen=true;document.getElementById('work-host').value='peer'",ui.context);
  await ui.elements.get('work-quota-refresh').listeners.click();
  assert.deepEqual(calls,['/api/work-usage?host=home&refresh=1']);
  assert.equal(vm.runInContext('workAccounts[0].windows[0].usedPercent',ui.context),20);
});


test('HTTP success with old snapshots stays visibly stale until source recovers', () => {
  const ui = dashboard();
  ui.context.applyHostSlice({hosts:[{name:'local',ok:false,stale:true,snapshot:{age_s:1320,last_error:'TimeoutExpired'}}],agents:[]});
  ui.context.paintClock('live');
  assert.equal(ui.elements.get('clock').dataset.state,'stale');
  assert.match(ui.elements.get('clock').textContent,/顯示舊資料/);
  assert.match(ui.elements.get('clock').title,/1320 秒前取樣/);
  ui.context.applyHostSlice({hosts:[{name:'local',ok:true,snapshot:{age_s:1,last_error:null}}],agents:[]});
  assert.equal(ui.elements.get('clock').dataset.state,'live');
  assert.doesNotMatch(ui.elements.get('clock').textContent,/舊資料/);
  ui.context.applyHostSlice({hosts:[{name:'local',ok:true,snapshot:{age_s:120,last_error:null}}],agents:[]});
  assert.equal(ui.elements.get('clock').dataset.state,'stale');
});

test('Antigravity usage names the upstream source and authentication scope', () => {
 const ui=dashboard();
 ui.render({hosts:[],agents:[{...agent('', 'RUNNING'),agent:'agy'}],summary:{}});
 ui.renderUsage({accounts:[{provider:'antigravity',account:'antigravity',upstream_source:'cli',auth_scope:'file',windows:[{label:'Gemini weekly',usedPercent:31}]}]});
 assert.match(ui.elements.get('agent-usage').innerHTML,/cli · 檔案登入/);
});

function retryAgent(overrides = {}) {
  return { ...agent('lab', 'RUNNING'), agent: 'agy', project: 'demo', retry: {
    enabled: true, phase: 'scheduled', attempts: 2, max_attempts: 5, next_at: 100018,
    revision: 7, can_continue: true, ...overrides,
  } };
}

test('auto-continue shows a live countdown, then waits for the host to confirm sending', async () => {
  let now = 100000000;
  class RetryClock extends Date { static now() { return now; } }
  const label = { dataset: { retryKey: 'lab:%1:123' }, textContent: '' };
  const ui = dashboard({ globals: { Date: RetryClock },
    document: { querySelectorAll: selector => selector === '[data-retry-key]' ? [label] : [] } });
  const current = retryAgent();
  label.dataset.retryKey = ui.context.agentKey(current);
  ui.render({ agents: [current] });
  ui.open(current);
  assert.match(ui.elements.get('list').innerHTML, /18 秒後繼續 · 已代送 2\/5 次/);
  assert.equal(ui.elements.get('sheet-retry-state').textContent, '18 秒後繼續 · 已代送 2/5 次');
  assert.equal(ui.elements.get('sheet-retry-toggle').getAttribute('aria-pressed'), 'true');
  assert.equal(ui.elements.get('sheet-retry-pause').hidden, false);
  assert.equal(ui.elements.get('sheet-retry-continue').hidden, false);
  now += 10000;
  ui.context.paintRetryStatuses();
  assert.match(label.textContent, /^8 秒後繼續/);
  assert.match(ui.elements.get('sheet-retry-state').textContent, /^8 秒後繼續/);
  now += 8000;
  ui.context.paintRetryStatuses();
  assert.match(label.textContent, /^等待主機確認續跑/);
  assert.match(ui.elements.get('sheet-retry-state').textContent, /^等待主機確認續跑/);
});

test('retry reasons distinguish native actions, exhaustion, manual handoff and old peers', () => {
  const ui = dashboard();
  const textFor = overrides => {
    ui.render({ agents: [retryAgent(overrides)] });
    return ui.elements.get('list').innerHTML;
  };
  assert.match(textFor({ phase: 'native_retry' }), /CLI 正在重試/);
  assert.match(textFor({ phase: 'quota_wait', native_resume: true }), /配額 .* 重置 · 由 CLI 自動繼續/);
  assert.doesNotMatch(textFor({ phase: 'quota_wait', native_resume: false }), /自動繼續/);
  assert.match(textFor({ phase: 'exhausted', attempts: 5, reason: '429 · 模型暫時無法使用' }),
    /429 · 重試已停止 · 已代送 5\/5 次 · 等待接手/);
  const blocked = retryAgent({ phase: 'available', enabled: false, can_enable: false, can_continue: false });
  ui.render({ agents: [blocked] });
  ui.open(blocked);
  assert.equal(ui.elements.get('sheet-retry-toggle').hidden, true);
  assert.equal(ui.elements.get('sheet-retry-continue').hidden, true);
  assert.equal(ui.elements.get('sheet-quick-continue').hidden, true);
  assert.equal(ui.elements.get('sheet-retry-state').textContent, '暫時性錯誤 · 等待接手');
  const legacy = { ...blocked, retry: undefined };
  ui.render({ agents: [legacy] });
  assert.equal(ui.elements.get('sheet-retry').hidden, true);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /data-retry-key/);
});

test('quota_wait offers a continue quick reply on the card and in the sheet', async () => {
  const sends = [];
  const ui = dashboard(async (url, options) => {
    if (url === '/api/send') {
      sends.push(JSON.parse(options.body));
      return jsonReply({ ok: true });
    }
    return jsonReply({ ok: true });
  });
  const current = retryAgent({
    phase: 'quota_wait', enabled: false, can_continue: false, native_resume: false,
    next_at: Math.floor(Date.now() / 1000) + 3000, reason: 'agy 個人配額已用盡，等待重置',
  });
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [current] });
  assert.match(ui.elements.get('list').innerHTML, /data-quick-reply="continue"/);
  assert.match(ui.elements.get('list').innerHTML, />continue</);
  ui.open(current);
  assert.equal(ui.elements.get('sheet-quick-continue').hidden, false);
  assert.equal(ui.elements.get('sheet-retry-continue').hidden, true);
  await ui.elements.get('sheet-quick-continue').listeners.click();
  await settle();
  assert.deepEqual(sends, [{
    host: 'lab', pane: '%1', pid: '123', text: 'continue', submit: true, images: [],
  }]);
  assert.equal(ui.elements.get('sheet-retry-message').textContent, '已送出 continue');
  // Temporary non-quota failures do not get the continue chip.
  const available = retryAgent({ phase: 'available', enabled: false, can_continue: false });
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [available] });
  assert.doesNotMatch(ui.elements.get('list').innerHTML, /data-quick-reply/);
});

test('retry controls use the returned revision and dispatch exactly one request per action', async () => {
  const requests = [];
  let release;
  const ui = dashboard(async (url, options) => {
    if (url !== '/api/retry') return jsonReply({ ok: true });
    const payload = JSON.parse(options.body);
    requests.push(payload);
    if (payload.action === 'continue') return new Promise(resolve => { release = resolve; });
    const phase = payload.action === 'pause' ? 'paused' : 'idle';
    return jsonReply({ ok: true, retry: retryAgent({ phase, enabled: payload.action !== 'disable',
      revision: payload.revision + 1 }).retry });
  });
  const current = retryAgent();
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [current] });
  ui.open(current);
  const resume = ui.elements.get('sheet-retry-continue');
  const first = resume.listeners.click();
  await resume.listeners.click();
  assert.equal(resume.disabled, true);
  assert.deepEqual(requests, [{ host: 'lab', pane: '%1', pid: '123', revision: 7, action: 'continue' }]);
  release(jsonReply({ ok: true, retry: retryAgent({ phase: 'scheduled', revision: 8, can_continue: false }).retry }));
  await first;
  assert.equal(resume.hidden, true);
  assert.equal(ui.elements.get('sheet-retry-message').textContent, '已要求主機確認後續跑');
  await ui.elements.get('sheet-retry-pause').listeners.click();
  assert.deepEqual(requests.at(-1), { host: 'lab', pane: '%1', pid: '123', revision: 8, action: 'pause' });
  assert.match(ui.elements.get('sheet-retry-state').textContent, /已暫停/);
  const toggle = ui.elements.get('sheet-retry-toggle');
  await toggle.listeners.click();
  assert.deepEqual(requests.at(-1), { host: 'lab', pane: '%1', pid: '123', revision: 9, action: 'disable' });
  assert.equal(toggle.getAttribute('aria-pressed'), 'false');
  await toggle.listeners.click();
  assert.deepEqual(requests.at(-1), { host: 'lab', pane: '%1', pid: '123', revision: 10, action: 'enable' });
  assert.equal(toggle.getAttribute('aria-pressed'), 'true');
});

test('stale retry snapshots hide their countdown and cannot send actions', async () => {
  const requests = [];
  const ui = dashboard(async (url, options) => {
    if (url === '/api/retry') requests.push(JSON.parse(options.body));
    return jsonReply({ ok: true });
  });
  const current = retryAgent();
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [current] });
  ui.open(current);
  ui.render({ hosts: [{ name: 'lab', ok: false, stale: true }], agents: [] });
  assert.match(ui.elements.get('list').innerHTML, /續跑狀態未更新/);
  assert.equal(ui.elements.get('sheet-retry-state').textContent, '續跑狀態未更新');
  for (const id of ['sheet-retry-toggle', 'sheet-retry-pause', 'sheet-retry-continue']) {
    const control = ui.elements.get(id);
    assert.equal(control.disabled, true);
    await control.listeners.click();
  }
  assert.deepEqual(requests, []);
});

test('phone layout sticks only the slim status bar while filters scroll away and desktop is untouched', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const barStart = html.indexOf('id="topbar"');
  const barEnd = html.indexOf('</header>', barStart);
  const bar = html.slice(barStart, barEnd);
  for (const id of ['work-open', 'clock', 'settings-toggle', 'meta', 'summary', 'refresh-bar']) {
    assert.ok(bar.includes(`id="${id}"`), `${id} belongs to the status bar`);
  }
  // The old ⋯ menu and ? popover are gone: one gear opens Settings, and their controls live in the dialog.
  for (const id of ['more-toggle', 'more-panel', 'info-wrap', 'info-toggle', 'font-size-ctrl', 'notify-toggle']) {
    assert.ok(!bar.includes(`id="${id}"`), `${id} no longer sits in the status bar`);
  }
  assert.ok(!bar.includes('id="project-filters"') && !bar.includes('id="agent-usage"'), 'filters and usage are not in the sticky bar');

  const marker = html.indexOf('/* Phones (<= 600px)');
  assert.ok(marker > 0, 'phone block exists');
  const desktop = html.slice(0, marker);
  const phone = html.slice(marker, html.indexOf('</style>', marker));
  assert.match(phone, /@media \(max-width: 600px\) \{/);
  assert.match(phone, /\n\s+header \{ display: contents; \}/);
  assert.match(phone, /\.topbar \{[^}]*position: sticky;[^}]*top: 0;/);
  assert.match(phone, /\.brand-actions > \.work-open \{[^}]*position: fixed;/);
  assert.match(phone, /\.host-pill\.empty:not\(\.active\):not\(\.bad\) \{ display: none; \}/);
  assert.match(phone, /\.card \.preview-line\.agent ~ \.preview-line\.user \{ display: none; \}/);
  assert.doesNotMatch(desktop, /header \{ display: contents/, 'header is only flattened on phones');
  assert.match(desktop, /\.brand-actions > \.settings-btn \{ order: 2; \}/);
  assert.match(phone, /\.settings-btn \{[^}]*order: 3;[^}]*width: 40px;/);
  // Tab order follows the screen: status chips, then the gear, then the new-work button.
  const order = id => bar.indexOf(`id="${id}"`);
  assert.ok(order('summary') < order('settings-toggle') && order('settings-toggle') < order('work-open'));
});

test('every control that used to hide in the ⋯ menu or ? popover now lives in its own Settings section', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const pane = id => {
    const start = html.indexOf(`id="settings-pane-${id}"`);
    assert.ok(start > 0, `settings-pane-${id} exists`);
    const next = html.indexOf('class="settings-pane"', start);
    return html.slice(start, next > 0 ? next : html.indexOf('</script>', start));
  };
  for (const id of ['font-size-ctrl', 'font-dec', 'font-reset', 'font-inc', 'notify-toggle', 'settings-meta']) {
    assert.ok(pane('general').includes(`id="${id}"`), `${id} is under 一般`);
  }
  for (const id of ['qr-form', 'qr-pinned-list', 'qr-learned-list', 'qr-import-btn']) {
    assert.ok(pane('replies').includes(`id="${id}"`), `${id} is under 快捷回覆`);
  }
  assert.ok(pane('usage').includes('id="settings-usage"'), 'the quota checklist mounts under 額度顯示');
  for (const id of ['info-panel', 'info-url', 'info-cmd', 'info-host', 'info-peers']) {
    assert.ok(pane('server').includes(`id="${id}"`), `${id} is under 連線與伺服器`);
  }
  for (const [id, scope] of [['general', '僅此裝置'], ['replies', '多裝置同步'], ['usage', '僅存於此瀏覽器']]) {
    assert.ok(pane(id).includes(`class="settings-scope">${scope}<`), `${id} states where its values are stored`);
  }
  assert.match(html, /class="settings-tab"[^>]*id="settings-tab-server"[^>]*>連線與伺服器<span class="settings-nav-dot" id="info-dot"/);
});

test('Settings traps Tab inside the dialog and leaves other keys alone', () => {
  const { ui } = infoDashboard(serverInfo());
  openSettingsSection(ui);
  const first = { focused: 0, focus() { this.focused += 1; }, getClientRects: () => [1] };
  const last = { focused: 0, focus() { this.focused += 1; }, getClientRects: () => [1] };
  const hidden = { focus() { throw new Error('hidden controls are skipped'); }, getClientRects: () => [] };
  ui.elements.get('settings-panel').querySelectorAll = () => [first, hidden, last];
  const tab = (shiftKey, active) => {
    ui.document.activeElement = active;
    const event = { key: 'Tab', shiftKey, prevented: false, preventDefault() { this.prevented = true; } };
    ui.elements.get('settings-panel').listeners.keydown(event);
    return event;
  };
  assert.equal(tab(false, last).prevented, true);
  assert.equal(first.focused, 1, 'Tab past the last control wraps to the first');
  assert.equal(tab(true, first).prevented, true);
  assert.equal(last.focused, 1, 'Shift+Tab before the first control wraps to the last');
  assert.equal(tab(false, first).prevented, false, 'Tab in the middle moves normally');
  const other = { key: 'a', preventDefault() { throw new Error('untouched'); } };
  ui.elements.get('settings-panel').listeners.keydown(other);
});

test('Settings repeats the status line and the pending-restart cue that the phone bar no longer shows', async () => {
  const ui = dashboard({ allowInfoFetch: true, fetchRequest: async () => jsonReply({
    ok: true, version: 'new', started_version: 'old', host: 'h', peers: [], fleet_only: false,
  }) });
  ui.render({ hosts: [{ name: 'alpha', ok: true }], agents: [agent('alpha', 'RUNNING')], summary: { tracked: 1, untracked: 0 } });
  assert.equal(ui.elements.get('settings-meta').textContent, ui.elements.get('meta').textContent);
  assert.match(ui.elements.get('settings-meta').textContent, /追蹤 1/);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ui.elements.get('settings-dot').hidden, false);
  assert.equal(ui.elements.get('info-dot').hidden, false);
  assert.match(ui.elements.get('settings-toggle').getAttribute('aria-label'), /程式已更新，需要重啟/);
});

test('section jumps clear the slim phone bar and fall back to the header elsewhere', () => {
  const ui = dashboard();
  const group = { open: false, style: {}, scrollIntoView() { this.scrolled = true; } };
  const rect = height => ({ getBoundingClientRect: () => ({ height }) });
  ui.document.getElementById = id => (id === 'group-later' || id === 'group-wait') ? group : ui.elements.get(id);
  const hosts = [{ name: 'alpha', ok: true }];
  ui.render({ hosts, agents: [{ ...review('one', 2, 2), host: 'alpha', later: true }, filterSession('codex', 'alpha', 'WAIT')] });
  assert.match(ui.elements.get('summary').innerHTML, /<span class="later-word">稍後<\/span>/);
  const jumpLater = () => ui.elements.get('summary').listeners.click({ target: { closest: s => s === '[data-later-jump]' ? {} : null } });
  const jumpWait = () => ui.elements.get('summary').listeners.click({ target: { closest: s => s === '.stat[data-group]' ? { dataset: { group: 'wait' } } : null } });

  // Phone: header is display: contents (height 0), so the sticky .topbar is what must be cleared.
  ui.context.window.getComputedStyle = () => ({ position: 'sticky' });
  ui.document.querySelector = selector => selector === '.topbar' ? rect(55.2) : selector === 'header' ? rect(0) : null;
  jumpLater();
  assert.equal(group.style.scrollMarginTop, '64px');
  group.style.scrollMarginTop = '';
  jumpWait();
  assert.equal(group.style.scrollMarginTop, '64px');

  // Wider screens: the header sticks, as before, and wait jumps keep using the stylesheet margin.
  ui.context.window.getComputedStyle = () => ({ position: 'static' });
  ui.document.querySelector = selector => selector === 'header' ? rect(292) : null;
  group.style.scrollMarginTop = '';
  jumpLater();
  assert.equal(group.style.scrollMarginTop, '300px');
  group.style.scrollMarginTop = '';
  jumpWait();
  assert.equal(group.style.scrollMarginTop, '');
});

test('running agy cards and sheets render live activity and tasks when preview.agent is empty', () => {
  const ui = dashboard();
  const runningAgy = {
    host: 'local',
    pane: '%121696',
    pid: '94058',
    session: '0',
    window: 'agy',
    window_index: 1,
    agent: 'agy',
    cli: 'agy',
    project: 'bb-mail-service',
    title: 'Completing Domain Verification',
    path: '/proj/bb-mail-service',
    state: 'RUNNING',
    category: 'running',
    tracked: true,
    pending: false,
    needs_review: false,
    unread: false,
    reviewed: false,
    revision: 4,
    acknowledged: 0,
    reason: '正在工作',
    age: '10s',
    preview: { users: ['確認 minday.com.tw resend key'], agent: '' },
    tasks: {
      total: 4,
      completed: 1,
      in_progress: 1,
      pending: 2,
      items: [
        { id: 1, subject: 'Inspect current minday and nocory keys', status: 'completed', active_form: '', blocked_by: [] },
        { id: 2, subject: 'Verify nocory key works for minday', status: 'in_progress', active_form: '', blocked_by: [] },
        { id: 3, subject: 'Deploy key update on VPS and local', status: 'pending', active_form: '', blocked_by: [] },
        { id: 4, subject: 'Verify end-to-end delivery', status: 'pending', active_form: '', blocked_by: [] },
      ],
    },
    activity: {
      title: 'Completing Domain Verification',
      summary: 'Finalizing DNS records and rotating Resend key on VPS.',
      action: 'Rotate minday Resend key on VPS',
      tools: 14,
    },
  };
  const runningWithAgentText = {
    ...runningAgy,
    pane: '%121693',
    pid: '52786',
    agent: 'codex',
    cli: 'codex',
    project: 'web-app-minday',
    preview: { users: ['更新方案 UI'], agent: '已驗證三種測試帳號，準備部署到 staging。' },
  };
  const idleAgy = {
    ...runningAgy,
    pane: '%97908',
    pid: '83343',
    state: 'IDLE',
    category: 'idle',
    reason: '已完成，已查看',
    preview: { users: ['銀行開戶調研'], agent: '已完成分析。' },
  };

  ui.render({ hosts: [{ name: 'local', ok: true }], agents: [runningAgy, runningWithAgentText, idleAgy] });
  const cardsHtml = ui.elements.get('list').innerHTML;
  // Running agy without preview.agent displays both tasks and live activity on its card.
  assert.match(cardsHtml, /aria-label="任務進度 1\/4"/);
  assert.match(cardsHtml, /card-activity/);
  assert.match(cardsHtml, /14 次動作/);
  assert.match(cardsHtml, /Finalizing DNS records and rotating Resend key on VPS\./);
  assert.match(cardsHtml, /↳ Rotate minday Resend key on VPS/);
  // Only the running agent without preview.agent renders card-activity (not the codex or idle cards).
  assert.equal((cardsHtml.match(/class="card-activity"/g) || []).length, 1);

  // Opening sheet shows both #sheet-tasks and #sheet-activity.
  ui.open(runningAgy);
  const sheetActivity = ui.elements.get('sheet-activity');
  assert.equal(sheetActivity.hidden, false);
  assert.match(sheetActivity.innerHTML, /目前進度/);
  assert.match(sheetActivity.innerHTML, /Completing Domain Verification/);
  assert.match(sheetActivity.innerHTML, /↳ Rotate minday Resend key on VPS/);

  // Opening idle sheet hides #sheet-activity.
  ui.open(idleAgy);
  assert.equal(ui.elements.get('sheet-activity').hidden, true);
});

test('compact quota ribbon renders by default, merges shared exhausted windows, and toggles detail panel', () => {
  const ui = dashboard();
  const futureReset = new Date(Date.now() + (4 * 86400 + 22 * 3600) * 1000).toISOString();
  const botReset = new Date(Date.now() + (1 * 86400 + 23 * 3600) * 1000).toISOString();
  ui.renderUsage({
    ok: true,
    host: 'local',
    providers: ['codex', 'cursor', 'antigravity'],
    accounts: [
      {
        provider: 'codex',
        account: 'cutebrady',
        plan: 'prolite',
        windows: [{ label: 'Weekly', shortLabel: '週', usedPercent: 91, resetsAt: futureReset, pace: { willLastToReset: false, deltaPercent: 70, etaSeconds: 3 * 3600 + 26 * 60 } }],
      },
      {
        provider: 'cursor',
        account: 'cutebrady',
        plan: 'Pro',
        windows: [
          { label: 'Monthly', shortLabel: '月', usedPercent: 100, resetsAt: futureReset },
          { label: 'API', shortLabel: 'API', usedPercent: 100, resetsAt: futureReset },
          { label: 'Auto', shortLabel: 'Auto', usedPercent: 100, resetsAt: futureReset },
          { label: 'Bot', shortLabel: 'Bot', usedPercent: 2, resetsAt: botReset },
        ],
      },
      {
        provider: 'antigravity',
        account: 'Antigravity',
        windows: [
          { label: 'Model A', shortLabel: 'A', usedPercent: 10 },
          { label: 'Model B', shortLabel: 'B', usedPercent: 80 },
          { label: 'Model C', shortLabel: 'C', usedPercent: 50 },
        ],
      },
    ],
  });
  const box = ui.elements.get('agent-usage');
  assert.match(box.innerHTML, /id="usage-ribbon">/);
  assert.match(box.innerHTML, /id="usage-panel" hidden>/);
  // Shared exhausted reset windows collapse into a single compact danger row while Bot remains visible.
  assert.match(box.innerHTML, /<svg class="ico ico-ban"[\s\S]*?<\/svg>月·API·Auto 已用盡/);
  assert.match(box.innerHTML, /預計 3h 26m 後用盡/);
  // Account with >2 windows shows an overflow badge in compact mode.
  assert.match(box.innerHTML, /\+1<\/span>/);

  // Clicking a compact card or detail toggle swaps to the full detail panel.
  box.listeners.click({ target: { closest: sel => sel === '[data-usage-toggle]' ? {} : null } });
  assert.match(box.innerHTML, /id="usage-ribbon" hidden>/);
  assert.match(box.innerHTML, /id="usage-panel">/);
  assert.match(box.innerHTML, /精簡/);
});

test('filter toolbar collapses by default, surfaces offline hosts and active chips, and clears inline', () => {
  const ui = dashboard();
  const hosts = [
    { name: 'Brian-MBP', ok: true },
    { name: 'brad-cicd-2', ok: false, error: 'timeout' },
  ];
  const agents = [
    filterSession('codex', 'Brian-MBP', 'RUNNING', { project: 'fx' }),
    filterSession('claude', 'Brian-MBP', 'WAIT', { project: 'agama' }),
  ];
  ui.render({ hosts, agents });

  // Collapsed by default, but offline host alert is surfaced immediately.
  assert.equal(ui.elements.get('filter-bar-row').hidden, false);
  assert.equal(ui.elements.get('filter-drawer').hidden, true);
  assert.equal(ui.elements.get('filter-toggle').getAttribute('aria-expanded'), 'false');
  assert.match(ui.elements.get('filter-alerts').innerHTML, /brad-cicd-2 offline/);

  // Clicking the offline alert opens the filter drawer.
  ui.elements.get('filter-alerts').listeners.click({ target: { closest: sel => sel === '[data-open-filters]' ? {} : null } });
  assert.equal(ui.elements.get('filter-drawer').hidden, false);
  assert.equal(ui.elements.get('filter-toggle').getAttribute('aria-expanded'), 'true');
  assert.equal(ui.elements.get('filter-alerts').hidden, true);

  // Selecting host + project shows removable inline chips even after collapsing the drawer.
  ui.elements.get('hosts').listeners.click({ target: { closest: () => ({ dataset: { host: 'Brian-MBP' } }) } });
  ui.elements.get('project-filters').listeners.click({ target: { closest: () => ({ dataset: { projectFilter: 'fx' } }) } });
  ui.elements.get('filter-toggle').listeners.click();
  assert.equal(ui.elements.get('filter-drawer').hidden, true);
  assert.equal(ui.elements.get('filter-active-chips').hidden, false);
  assert.match(ui.elements.get('filter-active-chips').innerHTML, /Brian-MBP ×/);
  assert.match(ui.elements.get('filter-active-chips').innerHTML, /專案：fx ×/);
  assert.match(ui.elements.get('filter-active-chips').innerHTML, /全部清除/);

  // Clicking "全部清除" resets both host and project filters.
  ui.elements.get('filter-active-chips').listeners.click({ target: { closest: sel => sel === '[data-clear-filters]' ? {} : null } });
  assert.equal(ui.elements.get('filter-active-chips').hidden, true);
  assert.match(ui.elements.get('filter-toggle-summary').textContent, /2 主機 · 2 專案/);
});

test('uploads queue with bounded concurrency and accept extensionless video or MIME-less images', async () => {
  const t = uploader({ holdUploads: true });
  await t.pick([
    imageFile('a.jpg', ''),
    { name: 'clip', type: 'video/mp4', size: 1200 },
    imageFile('b.png', ''),
    imageFile('c.webp', ''),
  ]);
  // Concurrency is capped at 2 in-flight uploads so mobile uplinks and heap do not saturate.
  assert.equal(t.held.length, 2);
  assert.deepEqual(t.uploads().map(c => c.body.filename || 'img').sort(), ['clip.mp4', 'img']);
  t.held.splice(0, 2).forEach(release => release());
  await flush();
  assert.equal(t.held.length, 2);
  t.held.splice(0, 2).forEach(release => release());
  await flush();
  assert.equal(t.uploads().length, 4);
  assert.doesNotMatch(t.chips(), /uploading|error/);
});

test('prepareImage falls back to raw supported image bytes when createImageBitmap fails', async () => {
  const calls = [];
  const ui = dashboard({
    globals: {
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      createImageBitmap: async () => { throw new Error('decode failed'); },
      FileReader: class {
        readAsDataURL(blob) {
          this.result = `data:image/jpeg;base64,b64-${blob.name}`;
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url === '/api/draft') return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      if (url === '/api/upload') {
        const body = JSON.parse(options.body);
        calls.push(body);
        return response({ ok: true, id: 'a'.repeat(32) + '.jpg' });
      }
      return response({ ok: true });
    },
  });
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  const input = ui.elements.get('sheet-file');
  input.files = [{ name: 'raw.jpg', type: 'image/jpeg', size: 2048 }];
  input.listeners.change();
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].data, 'b64-raw.jpg');
  assert.doesNotMatch(ui.elements.get('sheet-attachments').innerHTML, /error/);
});

test('transient 503 upload retries automatically and failed uploads keep retryable state across server draft fetch', async () => {
  let attempts = 0;
  let resolveServerDraft;
  let failAlways = true;
  const ui = dashboard({
    globals: {
      URLSearchParams,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      createImageBitmap: async f => ({ width: 10, height: 10, name: f.name }),
      FileReader: class {
        readAsDataURL(blob) {
          this.result = `data:application/octet-stream;base64,b64-${blob.name}`;
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    document: {
      createElement() {
        return {
          width: 0, height: 0,
          getContext: () => ({ fillRect() {}, drawImage() {} }),
          toBlob: cb => cb({ size: 500, name: 'x.jpg' }),
        };
      },
    },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/draft?')) {
        return new Promise(resolve => { resolveServerDraft = resolve; });
      }
      if (url === '/api/draft') return response({ ok: true, draft: { text: '', attachments: [], updated_at: 1 } });
      if (url === '/api/upload') {
        const body = JSON.parse(options.body);
        if (body.filename === 'flaky.txt') {
          attempts += 1;
          if (attempts === 1) return { ok: false, status: 503, json: async () => ({ ok: false, error: 'tmux busy; retry upload' }) };
          return response({ ok: true, id: '1'.repeat(32) + '.txt' });
        }
        if (body.filename === 'retryme.txt' && failAlways) {
          return { ok: false, status: 400, json: async () => ({ ok: false, error: 'bad file' }) };
        }
        return response({ ok: true, id: '2'.repeat(32) + '.txt' });
      }
      return response({ ok: true });
    },
  });
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  const input = ui.elements.get('sheet-file');
  input.files = [{ name: 'flaky.txt', type: 'text/plain', size: 100 }, { name: 'retryme.txt', type: 'text/plain', size: 100 }];
  input.listeners.change();
  await flush();
  assert.equal(attempts, 2);
  assert.match(ui.elements.get('sheet-status').textContent, /retryme\.txt 上傳失敗：bad file/);

  // Late server draft resolution must NOT wipe out the user's active/failed attachments.
  resolveServerDraft(response({ ok: true, draft: { text: 'old server text', attachments: [], updated_at: 9999999 } }));
  await flush();
  const keys = [...ui.elements.get('sheet-attachments').innerHTML.matchAll(/data-key="([^"]+)"/g)].map(m => m[1]);
  assert.equal(keys.length, 2);

  // Opening preview on the failed item shows error banner + retry button; retrying succeeds live.
  ui.elements.get('sheet-attachments').listeners.click({
    target: { closest: sel => sel === '.attachment[data-key]' ? { dataset: { key: keys[1] } } : null },
  });
  assert.equal(ui.elements.get('att-viewer').hidden, false);
  assert.equal(ui.elements.get('att-viewer-retry').hidden, false);
  assert.match(ui.elements.get('att-viewer-banner').textContent, /bad file/);

  failAlways = false;
  ui.elements.get('att-viewer-retry').listeners.click();
  await flush();
  assert.equal(ui.elements.get('att-viewer-retry').hidden, true);
  assert.match(ui.elements.get('att-viewer-meta').innerHTML, /已上傳/);
});

test('attachment preview lightbox supports swipe left/right, keyboard arrows, rail jump, video, remove, and sent mode', async () => {
  const ui = dashboard({
    globals: {
      URLSearchParams,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      createImageBitmap: async f => ({ width: 10, height: 10, name: f.name }),
      FileReader: class {
        readAsDataURL(blob) {
          this.result = `data:application/octet-stream;base64,b64-${blob.name}`;
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    document: {
      createElement() {
        return {
          width: 0, height: 0,
          getContext: () => ({ fillRect() {}, drawImage() {} }),
          toBlob: cb => cb({ size: 500, name: 'first.jpg' }),
        };
      },
    },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      if (url === '/api/upload') {
        const body = JSON.parse(options.body);
        const name = body.filename || 'first.jpg';
        return response({ ok: true, id: `id-${name}` });
      }
      return response({ ok: true });
    },
  });
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();
  const input = ui.elements.get('sheet-file');
  input.files = [
    imageFile('first.jpg'),
    imageFile('clip.mp4', 'video/mp4'),
    imageFile('notes.md', 'text/markdown'),
  ];
  input.listeners.change();
  await flush();
  const chipKeys = () => [...ui.elements.get('sheet-attachments').innerHTML.matchAll(/data-key="([^"]+)"/g)].map(m => m[1]);
  const keys = chipKeys();
  assert.equal(keys.length, 3);

  // Open on the first item.
  ui.elements.get('sheet-attachments').listeners.click({
    target: { closest: sel => sel === '.attachment[data-key]' ? { dataset: { key: keys[0] } } : null },
  });
  const viewer = ui.elements.get('att-viewer');
  const stage = ui.elements.get('att-viewer-stage');
  assert.equal(viewer.hidden, false);
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'first.jpg');
  assert.match(ui.elements.get('att-viewer-curr-slide').innerHTML, /<img class="att-preview-img"/);
  assert.equal(ui.elements.get('att-viewer-bottom').hidden, false);

  // Swipe left via pointer events advances to the video (index 1).
  ui.setNow(100);
  stage.listeners.pointerdown({ pointerId: 1, button: 0, clientX: 300, clientY: 200, target: { closest: () => null } });
  ui.setNow(150);
  stage.listeners.pointermove({ pointerId: 1, clientX: 160, clientY: 204 });
  ui.setNow(190);
  stage.listeners.pointerup({ pointerId: 1, clientX: 110, clientY: 205 });
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'clip.mp4');
  assert.match(ui.elements.get('att-viewer-curr-slide').innerHTML, /<video class="att-preview-video"/);

  // Keyboard ArrowRight switches instantly to notes.md (index 2).
  let prevented = false;
  ui.document.listeners.keydown({ key: 'ArrowRight', preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'notes.md');
  assert.match(ui.elements.get('att-viewer-curr-slide').innerHTML, /att-preview-text-card/);

  // Swipe right goes back to clip.mp4 (index 1).
  ui.setNow(300);
  stage.listeners.pointerdown({ pointerId: 2, button: 0, clientX: 80, clientY: 200, target: { closest: () => null } });
  ui.setNow(340);
  stage.listeners.pointermove({ pointerId: 2, clientX: 240, clientY: 202 });
  ui.setNow(370);
  stage.listeners.pointerup({ pointerId: 2, clientX: 280, clientY: 202 });
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'clip.mp4');

  // Rail thumbnail click jumps directly to index 0.
  ui.elements.get('att-viewer-rail').listeners.click({
    target: { closest: sel => sel === '[data-rail-index]' ? { dataset: { railIndex: '0' } } : null },
  });
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'first.jpg');

  // Removing inside the lightbox deletes the attachment and advances to the remaining first item.
  ui.elements.get('att-viewer-remove').listeners.click();
  assert.equal(chipKeys().length, 2);
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'clip.mp4');

  // Escape closes the attachment lightbox without closing the sheet.
  ui.document.listeners.keydown({ key: 'Escape', preventDefault() {} });
  assert.equal(viewer.hidden, true);
  assert.equal(ui.elements.get('sheet-root').hidden, false);

  // Sent attachment click opens read-only sent preview (no remove/retry controls).
  let linkPrevented = false;
  const sentLinks = [
    { dataset: { sentIndex: '0', sentId: 'a'.repeat(32) + '.jpg', sentName: 'sent1.jpg', sentKind: 'image' }, getAttribute: () => '/api/upload-file?id=1' },
    { dataset: { sentIndex: '1', sentId: 'b'.repeat(32) + '.mp4', sentName: 'sent2.mp4', sentKind: 'file' }, getAttribute: () => '/api/upload-file?id=2' },
  ];
  ui.elements.get('sheet-preview').listeners.click({
    preventDefault() { linkPrevented = true; },
    target: {
      closest: sel => sel === 'a.sent-attachment[data-sent-index]' ? {
        ...sentLinks[1],
        closest: g => g === '.sent-attachments' ? { querySelectorAll: () => sentLinks } : null,
      } : null,
    },
  });
  assert.equal(linkPrevented, true);
  assert.equal(viewer.hidden, false);
  assert.equal(ui.elements.get('att-viewer-title').textContent, 'sent2.mp4');
  assert.equal(ui.elements.get('att-viewer-remove').hidden, true);
  assert.equal(ui.elements.get('att-viewer-retry').hidden, true);
});

test('3-tier duplicate upload guard blocks metadata, sampled/full hash, and restored draft duplicates with a toast', async () => {
  const { createHash, webcrypto } = require('node:crypto');
  function blobFile(name, bytes, { type = 'application/octet-stream', lastModified = 1700000000000 } = {}) {
    const buf = bytes instanceof Uint8Array ? bytes : Buffer.from(bytes);
    return {
      name,
      type,
      size: buf.length,
      lastModified,
      slice(start = 0, end = buf.length) {
        const sub = buf.subarray(start, end);
        return { arrayBuffer: async () => sub.buffer.slice(sub.byteOffset, sub.byteOffset + sub.byteLength) };
      },
      async arrayBuffer() {
        return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
      },
    };
  }

  const uploads = [];
  const restoredBytes = Buffer.from('restored-draft-video-content-from-earlier');
  const restoredSha = createHash('sha256').update(restoredBytes).digest('hex');
  let failOnce = true;

  const ui = dashboard({
    globals: {
      URLSearchParams,
      crypto: webcrypto,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      FileReader: class {
        readAsDataURL(blob) {
          this.result = `data:application/octet-stream;base64,${Buffer.from(blob.name).toString('base64')}`;
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/draft?')) {
        return response({
          ok: true,
          draft: {
            text: 'existing',
            attachments: [{
              id: 'a'.repeat(32) + '.mp4',
              name: 'already-uploaded.mp4',
              kind: 'file',
              size: restoredBytes.length,
              sha256: restoredSha,
            }],
            updated_at: 500,
          },
        });
      }
      if (url === '/api/draft') return response({ ok: true, draft: { text: 'existing', attachments: [], updated_at: 500 } });
      if (url === '/api/upload') {
        const body = JSON.parse(options.body);
        uploads.push(body);
        if (body.filename === 'flaky.txt' && failOnce) {
          failOnce = false;
          return { ok: false, status: 400, json: async () => ({ ok: false, error: 'temporary reject' }) };
        }
        return response({ ok: true, id: `${uploads.length}`.padStart(32, 'b') + '.txt', bytes: 100 });
      }
      return response({ ok: true });
    },
  });

  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();

  const pick = async files => {
    await ui.context.addAttachments(files);
    await flush();
  };

  // Tier 3: re-selecting a file whose SHA-256 already exists in the restored server draft is blocked before upload.
  await pick([blobFile('renamed-copy.mp4', restoredBytes, { type: 'video/mp4', lastModified: 1700000099999 })]);
  assert.equal(uploads.length, 0);
  assert.equal(ui.elements.get('app-toast').hidden, false);
  assert.match(ui.elements.get('app-toast-text').textContent, /已略過重複檔案：renamed-copy\.mp4/);

  // Tier 2 (small file): uploading once succeeds; uploading renamed identical bytes is blocked with toast.
  await pick([blobFile('spec.md', 'same markdown payload', { type: 'text/markdown', lastModified: 1001 })]);
  assert.equal(uploads.length, 1);
  await pick([blobFile('spec-copy.md', 'same markdown payload', { type: 'text/markdown', lastModified: 2002 })]);
  assert.equal(uploads.length, 1);
  assert.match(ui.elements.get('app-toast-text').textContent, /已略過重複檔案：spec-copy\.md/);

  // Tier 2 (large >256KB file): identical head+mid+tail but different bytes between slices is NOT falsely blocked,
  // while an exact renamed duplicate IS blocked via head+mid+tail -> full SHA-256 confirmation.
  const largeA = Buffer.alloc(320 * 1024, 0x41);
  const largeB = Buffer.alloc(320 * 1024, 0x41);
  largeB[90 * 1024] = 0x42; // differs outside head/mid/tail 64KB slices
  await pick([blobFile('big-a.mp4', largeA, { type: 'video/mp4', lastModified: 3001 })]);
  await pick([blobFile('big-b.mp4', largeB, { type: 'video/mp4', lastModified: 3002 })]);
  assert.equal(uploads.length, 3);
  await pick([blobFile('big-a-dup.mp4', largeA, { type: 'video/mp4', lastModified: 3003 })]);
  assert.equal(uploads.length, 3);
  assert.match(ui.elements.get('app-toast-text').textContent, /已略過重複檔案：big-a-dup\.mp4/);

  // Re-picking a file whose previous upload failed automatically retries it instead of creating a duplicate.
  await pick([blobFile('flaky.txt', 'retry-payload', { type: 'text/plain', lastModified: 4001 })]);
  assert.equal(uploads.length, 4);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /attachment error file/);
  await pick([blobFile('flaky.txt', 'retry-payload', { type: 'text/plain', lastModified: 4001 })]);
  assert.equal(uploads.length, 5);
  assert.doesNotMatch(ui.elements.get('sheet-attachments').innerHTML, /attachment error/);
  assert.match(ui.elements.get('app-toast-text').textContent, /已為失敗檔案重新上傳：flaky\.txt/);

  // Removing a file allows re-uploading it cleanly later.
  const keys = [...ui.elements.get('sheet-attachments').innerHTML.matchAll(/data-key="([^"]+)"/g)].map(m => m[1]);
  ui.elements.get('sheet-attachments').listeners.click({
    target: { closest: sel => sel === '[data-remove]' ? {} : sel === '.attachment[data-key]' ? { dataset: { key: keys[keys.length - 1] } } : null },
  });
  await pick([blobFile('flaky.txt', 'retry-payload', { type: 'text/plain', lastModified: 4001 })]);
  assert.equal(uploads.length, 6);
});

test('upload progress bar tracks XHR percentage, zip/remote processing labels, and lightbox status', async () => {
  const flush = async () => { for (let i = 0; i < 8; i += 1) await new Promise(r => setImmediate(r)); };
  const xhrs = [];
  class MockXMLHttpRequest {
    constructor() {
      this.headers = {};
      this.upload = {};
      this.status = 0;
      this.responseText = '';
      this.aborted = false;
      xhrs.push(this);
    }
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader(k, v) { this.headers[k] = v; }
    send(body) { this.body = body; }
    abort() {
      this.aborted = true;
      if (this.onabort) this.onabort();
    }
    emitProgress(loaded, total) {
      if (this.upload.onprogress) this.upload.onprogress({ lengthComputable: true, loaded, total });
    }
    emitUploadDone() {
      if (this.upload.onload) this.upload.onload();
    }
    respond(status, payload) {
      this.status = status;
      this.responseText = JSON.stringify(payload);
      if (this.onload) this.onload();
    }
  }
  const response = body => ({ ok: true, status: 200, json: async () => body });
  const ui = dashboard({
    globals: {
      XMLHttpRequest: MockXMLHttpRequest,
      URLSearchParams,
      URL: { createObjectURL: () => 'blob:mock-preview', revokeObjectURL() {} },
      FileReader: class {
        readAsDataURL() {
          this.result = 'data:application/octet-stream;base64,QUJD';
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    fetchRequest: async (url) => {
      if (url.startsWith('/api/preview')) return response({ ok: true, agent: 'ready', users: [] });
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      return response({ ok: true });
    },
  });

  const localAgent = agent('lab', 'WAIT');
  const remoteAgent = { host: 'gpu-peer', state: 'WAIT', tracked: true, pending: false, pane: '%2', pid: '456' };
  ui.render({
    agents: [localAgent, remoteAgent],
    hosts: [
      { name: 'lab', source: 'local', online: true },
      { name: 'gpu-peer', source: 'peer', online: true },
    ],
  });
  ui.open(localAgent);
  await flush();

  // Local zip upload: 0% -> 45% -> 99% clamp -> 解壓中… -> ready
  ui.context.addAttachments([{ name: 'archive.zip', type: 'application/zip', size: 2048 }]);
  await flush();
  assert.equal(xhrs.length, 1);
  // Raw body on the wire: routing fields in the query, bytes untouched, no base64 framing.
  assert.equal(xhrs[0].url, '/api/upload-bin?host=lab&pane=%251&pid=123&filename=archive.zip');
  assert.equal(xhrs[0].headers['Content-Type'], 'application/octet-stream');
  assert.equal(xhrs[0].headers['X-Tmux-Attn-Request'], '1');
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /· 0%/);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /width:0%/);

  // Open lightbox while uploading and verify live banner updates without throwing.
  const firstKey = ui.elements.get('sheet-attachments').innerHTML.match(/data-key="([^"]+)"/)[1];
  ui.context.openComposerAttachmentPreview(firstKey);
  xhrs[0].emitProgress(45, 100);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /· 45%/);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /width:45%/);
  assert.match(ui.elements.get('att-viewer-banner').textContent, /45%/);

  xhrs[0].emitProgress(100, 100);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /· 99%/);

  xhrs[0].emitUploadDone();
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /解壓中…/);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /data-indeterminate="true"/);
  assert.match(ui.elements.get('att-viewer-banner').textContent, /正在解壓縮檔案/);

  xhrs[0].respond(200, { ok: true, id: 'a'.repeat(32) + '.zip', bytes: 2048, extracted: 3 });
  await flush();
  assert.doesNotMatch(ui.elements.get('sheet-attachments').innerHTML, /attachment-progress/);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /已解壓縮/);
  ui.context.closeAttViewer({ restoreFocus: false });

  // Remote peer host shows 轉傳中… after bytes reach the hub.
  ui.open(remoteAgent);
  await flush();
  ui.context.addAttachments([{ name: 'demo.mp4', type: 'video/mp4', size: 5000 }]);
  await flush();
  assert.equal(xhrs.length, 2);
  xhrs[1].emitProgress(70, 100);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /· 70%/);
  xhrs[1].emitUploadDone();
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /轉傳中…/);
  xhrs[1].respond(200, { ok: true, id: 'b'.repeat(32) + '.mp4', bytes: 5000 });
  await flush();
  assert.doesNotMatch(ui.elements.get('sheet-attachments').innerHTML, /attachment-progress/);
});

test('removing an in-flight upload aborts XHR without error and transient 503 retries cleanly', async () => {
  const flush = async () => { for (let i = 0; i < 8; i += 1) await new Promise(r => setImmediate(r)); };
  const xhrs = [];
  class MockXMLHttpRequest {
    constructor() {
      this.upload = {};
      this.status = 0;
      this.responseText = '';
      this.aborted = false;
      xhrs.push(this);
    }
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader() {}
    send(body) { this.body = body; }
    abort() {
      this.aborted = true;
      if (this.onabort) this.onabort();
    }
    respond(status, payload) {
      this.status = status;
      this.responseText = JSON.stringify(payload);
      if (this.onload) this.onload();
    }
  }
  const response = body => ({ ok: true, status: 200, json: async () => body });
  const ui = dashboard({
    globals: {
      XMLHttpRequest: MockXMLHttpRequest,
      URLSearchParams,
      URL: { createObjectURL: () => 'blob:mock-preview', revokeObjectURL() {} },
      FileReader: class {
        readAsDataURL() {
          this.result = 'data:text/plain;base64,QUJD';
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    fetchRequest: async (url) => {
      if (url.startsWith('/api/preview')) return response({ ok: true, agent: 'ready', users: [] });
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      return response({ ok: true });
    },
  });

  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();

  // Removing an in-flight attachment aborts its XHR cleanly and shows no error status.
  ui.context.addAttachments([{ name: 'cancel-me.pdf', type: 'application/pdf', size: 1024 }]);
  await flush();
  assert.equal(xhrs.length, 1);
  const cancelKey = ui.elements.get('sheet-attachments').innerHTML.match(/data-key="([^"]+)"/)[1];
  ui.context.removeAttachment(cancelKey);
  await flush();
  assert.equal(xhrs[0].aborted, true);
  assert.equal(xhrs.length, 1);
  assert.equal(ui.elements.get('sheet-status').textContent, '');

  // Transient 503 on XHR automatically retries once and succeeds.
  ui.context.addAttachments([{ name: 'retry.txt', type: 'text/plain', size: 128 }]);
  await flush();
  assert.equal(xhrs.length, 2);
  xhrs[1].respond(503, { ok: false, error: 'tmux busy; retry upload' });
  await flush();
  assert.equal(xhrs.length, 3);
  xhrs[2].respond(200, { ok: true, id: 'c'.repeat(32) + '.txt', bytes: 128 });
  await flush();
  assert.doesNotMatch(ui.elements.get('sheet-attachments').innerHTML, /error|uploading/);
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /retry\.txt/);
});

test('quick reply bar filters by agent, inserts without overwriting drafts, and auto-sends bolt items', async () => {
  const flush = async () => { for (let i = 0; i < 8; i += 1) await new Promise(r => setImmediate(r)); };
  const sent = [];
  let qrPayload = {
    ok: true,
    pinned: [
      { id: 'qr-aaaaaaaaaaaa', text: '好，照這樣做', label: '照這樣做', auto_send: true, agent: '', sort_order: 0 },
      { id: 'qr-bbbbbbbbbbbb', text: '/compact', label: '/compact', auto_send: false, agent: 'claude', sort_order: 1 },
      { id: 'qr-cccccccccccc', text: '跑測試並修到過', label: '', auto_send: false, agent: '', sort_order: 2 },
    ],
    learned: [
      { norm: '繼續', text: '繼續', count: 4, last_used: 1700000000, agent: '' },
    ],
    hidden_count: 0,
  };
  const response = body => ({ ok: true, status: 200, json: async () => body });
  const ui = dashboard({
    allowQuickRepliesFetch: true,
    fetchRequest: async (url, options = {}) => {
      if (url === '/api/quick-replies' && (!options.method || options.method === 'GET')) return response(qrPayload);
      if (url.startsWith('/api/preview')) return response({ ok: true, agent: 'done', users: [] });
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      if (url === '/api/send') {
        sent.push(JSON.parse(options.body));
        return response({ ok: true, pane: '%1', pid: '123', host: 'lab' });
      }
      return response({ ok: true });
    },
  });

  const claudeAgent = { ...agent('lab', 'WAIT'), agent: 'claude' };
  const codexAgent = { ...agent('lab', 'WAIT'), pane: '%2', pid: '456', agent: 'codex' };
  ui.render({ agents: [claudeAgent, codexAgent] });

  // Claude sheet sees /compact, global pinned, and learned chips.
  ui.open(claudeAgent);
  await flush();
  const strip = ui.elements.get('sheet-qr-strip');
  assert.match(strip.innerHTML, /照這樣做/);
  assert.match(strip.innerHTML, /\/compact/);
  assert.match(strip.innerHTML, /跑測試並修到過/);
  assert.match(strip.innerHTML, /繼續/);

  // Clicking non-auto-send chip inserts into empty textarea; clicking learned chip appends on a new line.
  strip.listeners.click({
    target: { closest: sel => sel === '[data-qr-pinned]' ? { dataset: { qrPinned: 'qr-bbbbbbbbbbbb' } } : null },
  });
  assert.equal(ui.elements.get('sheet-text').value, '/compact');
  strip.listeners.click({
    target: { closest: sel => sel === '[data-qr-learned]' ? { dataset: { qrLearned: '0' } } : null },
  });
  assert.equal(ui.elements.get('sheet-text').value, '/compact\n繼續');

  // Clicking ⚡ auto_send chip sends immediately and keeps sheet open because composer still has a draft.
  strip.listeners.click({
    target: { closest: sel => sel === '[data-qr-pinned]' ? { dataset: { qrPinned: 'qr-aaaaaaaaaaaa' } } : null },
  });
  await flush();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].text, '好，照這樣做');
  assert.equal(sent[0].submit, true);
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  assert.match(ui.elements.get('sheet-status').textContent, /已送出：照這樣做/);

  // Clearing draft then clicking ⚡ auto_send sends and closes sheet.
  ui.elements.get('sheet-text').value = '';
  strip.listeners.click({
    target: { closest: sel => sel === '[data-qr-pinned]' ? { dataset: { qrPinned: 'qr-aaaaaaaaaaaa' } } : null },
  });
  await flush();
  assert.equal(sent.length, 2);
  assert.equal(ui.elements.get('sheet-root').hidden, true);

  // Opening Codex sheet hides Claude-only /compact chip.
  ui.open(codexAgent);
  await flush();
  assert.doesNotMatch(strip.innerHTML, /\/compact/);
  assert.match(strip.innerHTML, /跑測試並修到過/);
});

test('quick reply manager creates, edits, reorders, pins learned phrases, hides/unhides, and imports history', async () => {
  const flush = async () => { for (let i = 0; i < 8; i += 1) await new Promise(r => setImmediate(r)); };
  const actions = [];
  let state = {
    ok: true,
    pinned: [
      { id: 'qr-111111111111', text: '先跑測試', label: '', auto_send: false, agent: '', sort_order: 0 },
      { id: 'qr-222222222222', text: '繼續', label: '', auto_send: true, agent: '', sort_order: 1 },
    ],
    learned: [
      { norm: '幫我看一下 diff', text: '幫我看一下 diff', count: 3, last_used: 1700000000, agent: '' },
    ],
    hidden_count: 0,
  };
  const response = body => ({ ok: true, status: 200, json: async () => body });
  const ui = dashboard({
    allowQuickRepliesFetch: true,
    fetchRequest: async (url, options = {}) => {
      if (url === '/api/quick-replies' && (!options.method || options.method === 'GET')) return response(state);
      if (url === '/api/quick-replies' && options.method === 'POST') {
        const body = JSON.parse(options.body);
        actions.push(body);
        if (body.action === 'save') {
          if (body.id) {
            state.pinned = state.pinned.map(r => r.id === body.id ? { ...r, ...body } : r);
          } else {
            state.pinned = state.pinned.concat({ id: 'qr-333333333333', text: body.text, label: body.label || '', auto_send: !!body.auto_send, agent: body.agent || '', sort_order: state.pinned.length });
          }
        } else if (body.action === 'reorder') {
          state.pinned = body.ids.map((id, idx) => ({ ...state.pinned.find(r => r.id === id), sort_order: idx }));
        } else if (body.action === 'pin_learned') {
          const hit = state.learned.find(r => r.norm === body.norm);
          state.learned = state.learned.filter(r => r.norm !== body.norm);
          state.pinned = state.pinned.concat({ id: 'qr-444444444444', text: hit.text, label: '', auto_send: !!body.auto_send, agent: '', sort_order: state.pinned.length });
        } else if (body.action === 'hide_learned') {
          state.learned = state.learned.filter(r => r.norm !== body.norm);
          state.hidden_count += 1;
        } else if (body.action === 'unhide_all') {
          state.hidden_count = 0;
        } else if (body.action === 'import_history') {
          return response({ ...state, scanned_files: 4, imported: 2 });
        } else if (body.action === 'delete') {
          state.pinned = state.pinned.filter(r => r.id !== body.id);
        }
        return response(state);
      }
      if (url.startsWith('/api/preview')) return response({ ok: true, agent: 'ok', users: [] });
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      return response({ ok: true });
    },
  });

  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();

  // The sheet's manage button deep-links into Settings → 快捷回覆.
  ui.elements.get('settings-overlay').hidden = true;
  ui.elements.get('sheet-qr-manage').listeners.click();
  await flush();
  assert.equal(ui.elements.get('settings-overlay').hidden, false);
  assert.equal(ui.elements.get('settings-pane-replies').hidden, false);
  assert.equal(ui.elements.get('settings-pane-general').hidden, true);
  assert.match(ui.elements.get('qr-pinned-list').innerHTML, /先跑測試/);
  assert.match(ui.elements.get('qr-learned-list').innerHTML, /用過 3 次/);

  // Create a new pinned quick reply.
  ui.elements.get('qr-input-text').value = 'commit 並 push';
  ui.elements.get('qr-input-label').value = 'Commit';
  ui.elements.get('qr-input-agent').value = 'codex';
  ui.elements.get('qr-input-autosend').checked = true;
  await ui.elements.get('qr-form').listeners.submit({ preventDefault() {} });
  await flush();
  assert.equal(actions[0].action, 'save');
  assert.equal(actions[0].auto_send, true);
  assert.match(ui.elements.get('qr-pinned-list').innerHTML, /Commit/);

  // Move second item up -> reorder.
  await ui.elements.get('qr-pinned-list').listeners.click({
    target: { closest: sel => sel === '[data-qr-row-id]' ? { dataset: { qrRowId: 'qr-222222222222' } } : sel === '[data-qr-move]' ? { dataset: { qrMove: '-1' } } : null },
  });
  await flush();
  assert.equal(actions[1].action, 'reorder');
  assert.equal(actions[1].ids[0], 'qr-222222222222');

  // Pin learned phrase with ⚡.
  await ui.elements.get('qr-learned-list').listeners.click({
    target: { closest: sel => sel === '[data-qr-learned-idx]' ? { dataset: { qrLearnedIdx: '0' } } : sel === '[data-qr-pin]' ? { dataset: { qrPin: 'send' } } : null },
  });
  await flush();
  assert.equal(actions[2].action, 'pin_learned');
  assert.equal(actions[2].auto_send, true);

  // Import history button reports scanned count.
  await ui.elements.get('qr-import-btn').listeners.click();
  await flush();
  assert.equal(actions[3].action, 'import_history');
  assert.match(ui.elements.get('qr-status').textContent, /4 份近期對話匯入 2 句/);

  // Escape closes Settings without closing the reply sheet underneath it.
  ui.document.listeners.keydown({ key: 'Escape', preventDefault() {} });
  assert.equal(ui.elements.get('settings-overlay').hidden, true);
  assert.equal(ui.elements.get('sheet-root').hidden, false);
});

test('sheet layout keeps AI reply spacious: unified scroll, collapsed all-done tasks, and compact idle retry', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const scrollStart = html.indexOf('id="sheet-scroll"');
  const scrollEnd = html.indexOf('id="sheet-ask"');
  assert.ok(scrollStart > 0 && scrollEnd > scrollStart, 'sheet-scroll wraps middle content before sheet-ask');
  const scrollBlock = html.slice(scrollStart, scrollEnd);
  for (const id of ['sheet-path', 'sheet-retry', 'sheet-tasks', 'sheet-activity', 'sheet-preview']) {
    assert.ok(scrollBlock.includes(`id="${id}"`), `${id} lives inside #sheet-scroll`);
  }

  const classes = { tasks: new Set(), retry: new Set() };
  const makeClassList = bag => ({
    add: cls => bag.add(cls),
    remove: cls => bag.delete(cls),
    toggle: (cls, force) => {
      if (force === undefined) bag.has(cls) ? bag.delete(cls) : bag.add(cls);
      else if (force) bag.add(cls);
      else bag.delete(cls);
    },
  });

  const ui = dashboard();
  ui.elements.get('sheet-tasks').classList = makeClassList(classes.tasks);
  ui.elements.get('sheet-retry').classList = makeClassList(classes.retry);

  const doneSession = {
    ...agent('lab', 'IDLE'),
    agent: 'agy',
    tasks: {
      items: [
        { id: '1', subject: 'Step 1', status: 'completed' },
        { id: '2', subject: 'Step 2', status: 'completed' },
        { id: '3', subject: 'Step 3', status: 'completed' },
      ],
    },
    retry: { enabled: false, can_enable: true, phase: 'idle', can_continue: false, revision: 1, attempts: 0, max_attempts: 5 },
  };
  const activeRetrySession = {
    ...agent('lab', 'WAIT'),
    pane: '%2',
    pid: '456',
    agent: 'claude',
    retry: { enabled: true, can_enable: true, phase: 'scheduled', next_at: 200, revision: 1, attempts: 1, max_attempts: 5, can_continue: true },
  };

  ui.render({
    hosts: [{ name: 'lab', ok: true, source: 'local' }],
    agents: [doneSession, activeRetrySession],
  });
  ui.open(doneSession);

  // All-done tasks collapse to a single summary bar by default.
  const tasksEl = ui.elements.get('sheet-tasks');
  assert.equal(tasksEl.hidden, false);
  assert.equal(classes.tasks.has('all-done-collapsed'), true);
  assert.match(tasksEl.innerHTML, /3\/3/);
  assert.match(tasksEl.innerHTML, /展開清單/);
  assert.doesNotMatch(tasksEl.innerHTML, /Step 1/);

  // Tapping 展開清單 expands the full list; tapping 收合清單 collapses it again.
  tasksEl.listeners.click({ target: { closest: sel => sel === '[data-tasks-all-toggle]' ? {} : null } });
  assert.equal(classes.tasks.has('all-done-collapsed'), false);
  assert.match(tasksEl.innerHTML, /Step 1/);
  assert.match(tasksEl.innerHTML, /收合清單/);
  tasksEl.listeners.click({ target: { closest: sel => sel === '[data-tasks-all-toggle]' ? {} : null } });
  assert.equal(classes.tasks.has('all-done-collapsed'), true);
  assert.doesNotMatch(tasksEl.innerHTML, /Step 1/);

  // Idle/disabled auto-retry uses compact mode; active scheduled retry does not.
  assert.equal(classes.retry.has('compact'), true);
  ui.open(activeRetrySession);
  assert.equal(classes.retry.has('compact'), false);
});

test('every CSS custom property used without a fallback is defined', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const css = [...html.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)].map(m => m[1]).join('\n');
  const defined = new Set([...css.matchAll(/(--[\w-]+)\s*:/g)].map(m => m[1]));
  // Set per element from JS through an inline style attribute.
  const setInline = new Set(['--project-tint']);
  const undefinedVars = new Set();
  for (const [, name] of css.matchAll(/var\(\s*(--[\w-]+)\s*\)/g)) {
    if (!defined.has(name) && !setInline.has(name)) undefinedVars.add(name);
  }
  // An undefined --surface once left the quick-reply manager panel transparent.
  assert.deepEqual([...undefinedVars], []);
});

function memoryStorage(initial = {}) {
  const values = { ...initial };
  return {
    values,
    getItem: key => (key in values ? values[key] : null),
    setItem: (key, value) => { values[key] = String(value); },
    removeItem: key => { delete values[key]; },
  };
}

function visibilityUsage() {
  const window = usedPercent => [{ label: 'Weekly', shortLabel: '週', usedPercent }];
  return {
    ok: true,
    host: 'local',
    providers: ['codex', 'claude'],
    accounts: [
      { provider: 'codex', account: 'alice', windows: window(10) },
      { provider: 'codex', account: 'bob', windows: window(20) },
      { provider: 'claude', account: 'carol', windows: window(30) },
    ],
  };
}

function toggleUsageVisibility(box, key, checked) {
  const input = { checked, dataset: { usageVis: key } };
  box.listeners.change({ target: { closest: sel => (sel === '[data-usage-vis]' ? input : null) } });
}

function clickUsage(box, selector) {
  box.listeners.click({ target: { closest: sel => (sel === selector ? {} : null) } });
}

test('quota visibility checklist lives in Settings, hides single accounts or whole providers, and persists the choice', () => {
  const localStorage = memoryStorage();
  const ui = dashboard({ globals: { localStorage } });
  ui.elements.get('settings-overlay').hidden = true;
  ui.renderUsage(visibilityUsage());
  const box = ui.elements.get('agent-usage');
  const checklist = ui.elements.get('settings-usage');
  assert.match(box.innerHTML, /data-usage-filter-toggle/);
  assert.doesNotMatch(box.innerHTML, /id="usage-filter"/);
  for (const name of ['alice', 'bob', 'carol']) assert.match(box.innerHTML, new RegExp(`data-usage-account="${name}"`));

  // The ribbon's 顯示 button opens Settings on 額度顯示 instead of expanding a panel in place.
  clickUsage(box, '[data-usage-filter-toggle]');
  assert.equal(ui.elements.get('settings-overlay').hidden, false);
  assert.equal(ui.elements.get('settings-pane-usage').hidden, false);
  assert.doesNotMatch(box.innerHTML, /id="usage-filter"/);
  assert.match(checklist.innerHTML, /id="usage-filter"/);
  for (const key of ['codex', 'codex/alice', 'codex/bob', 'claude']) {
    assert.match(checklist.innerHTML, new RegExp(`data-usage-vis="${key}" checked`));
  }
  // A provider with a single account needs no nested account row.
  assert.doesNotMatch(checklist.innerHTML, /data-usage-vis="claude\/carol"/);

  toggleUsageVisibility(checklist, 'codex/bob', false);
  assert.doesNotMatch(box.innerHTML, /data-usage-account="bob"/);
  assert.match(box.innerHTML, /data-usage-account="alice"/);
  assert.match(box.innerHTML, /data-usage-account="carol"/);
  assert.match(box.innerHTML, /隱藏 1/);
  assert.deepEqual(JSON.parse(localStorage.values['tmux-attn:usage-hidden']), ['codex/bob']);

  toggleUsageVisibility(checklist, 'claude', false);
  assert.doesNotMatch(box.innerHTML, /data-usage-account="carol"/);
  assert.deepEqual(JSON.parse(localStorage.values['tmux-attn:usage-hidden']).sort(), ['claude', 'codex/bob']);

  // Hiding a provider disables its account rows without losing their own choice.
  toggleUsageVisibility(checklist, 'codex', false);
  assert.match(checklist.innerHTML, /data-usage-vis="codex\/alice" disabled/);
  toggleUsageVisibility(checklist, 'codex', true);
  assert.match(box.innerHTML, /data-usage-account="alice"/);
  assert.doesNotMatch(box.innerHTML, /data-usage-account="bob"/);
});

test('hiding every quota item keeps the panel reachable, explains why, and can be reset', () => {
  const localStorage = memoryStorage();
  const ui = dashboard({ globals: { localStorage } });
  ui.renderUsage(visibilityUsage());
  const box = ui.elements.get('agent-usage');
  const checklist = ui.elements.get('settings-usage');
  clickUsage(box, '[data-usage-filter-toggle]');
  toggleUsageVisibility(checklist, 'codex', false);
  toggleUsageVisibility(checklist, 'claude', false);

  assert.doesNotMatch(box.innerHTML, /暫時無法讀取用量/);
  assert.match(box.innerHTML, /已隱藏全部額度/);
  assert.match(box.innerHTML, /data-usage-filter-toggle/, 'the way back into Settings stays on the ribbon');
  assert.match(checklist.innerHTML, /id="usage-filter"/);
  assert.match(checklist.innerHTML, /data-usage-vis-reset/);
  assert.doesNotMatch(box.innerHTML, /data-usage-toggle/);

  clickUsage(checklist, '[data-usage-vis-reset]');
  for (const name of ['alice', 'bob', 'carol']) assert.match(box.innerHTML, new RegExp(`data-usage-account="${name}"`));
  assert.equal('tmux-attn:usage-hidden' in localStorage.values, false);
  assert.doesNotMatch(checklist.innerHTML, /data-usage-vis-reset/);
});

test('saved quota visibility is restored on load and ignores malformed storage', () => {
  const restored = dashboard({ globals: { localStorage: memoryStorage({ 'tmux-attn:usage-hidden': JSON.stringify(['codex/alice', 'claude', 7, null]) }) } });
  restored.renderUsage(visibilityUsage());
  const html = restored.elements.get('agent-usage').innerHTML;
  assert.doesNotMatch(html, /data-usage-account="alice"/);
  assert.doesNotMatch(html, /data-usage-account="carol"/);
  assert.match(html, /data-usage-account="bob"/);

  for (const raw of ['not json', '{"a":1}', '"codex"']) {
    const ui = dashboard({ globals: { localStorage: memoryStorage({ 'tmux-attn:usage-hidden': raw }) } });
    ui.renderUsage(visibilityUsage());
    for (const name of ['alice', 'bob', 'carol']) assert.match(ui.elements.get('agent-usage').innerHTML, new RegExp(`data-usage-account="${name}"`));
  }
});

test('quota visibility still works in memory when browser storage is blocked', () => {
  const blocked = {
    getItem() { throw new Error('blocked'); },
    setItem() { throw new Error('blocked'); },
    removeItem() { throw new Error('blocked'); },
  };
  const ui = dashboard({ globals: { localStorage: blocked } });
  ui.renderUsage(visibilityUsage());
  const box = ui.elements.get('agent-usage');
  toggleUsageVisibility(ui.elements.get('settings-usage'), 'codex/alice', false);
  assert.doesNotMatch(box.innerHTML, /data-usage-account="alice"/);
  assert.match(box.innerHTML, /data-usage-account="bob"/);
});

test('the new-work agent picker hides quota for hidden items but still offers the agent', () => {
  const ui = dashboard({ globals: { localStorage: memoryStorage({ 'tmux-attn:usage-hidden': JSON.stringify(['codex/alice', 'claude']) }) } });
  const run = code => vm.runInContext(code, ui.context);
  run(`workAccounts = ${JSON.stringify(visibilityUsage().accounts)}`);
  const codex = run("workQuotaHtml('codex')");
  assert.doesNotMatch(codex, /alice/);
  assert.match(codex, /work-quota-meter/);
  assert.match(run("workQuotaText('codex')"), /剩 80%/);
  assert.doesNotMatch(run("workQuotaText('codex')"), /剩 90%/);
  const claude = run("workQuotaHtml('claude')");
  assert.doesNotMatch(claude, /work-quota-meter/);
  assert.match(claude, /額度已隱藏/);
});

// ---- image annotation editor ----
function recordingContext() {
  const calls = [];
  const store = {};
  const ctx = new Proxy(store, {
    get: (target, prop) => (prop in target ? target[prop] : (...args) => { calls.push([prop, ...args]); }),
    set: (target, prop, value) => { target[prop] = value; calls.push(['set', prop, value]); return true; },
  });
  return { ctx, calls };
}

test('annotation helpers map pointers into the image, drop stray taps, and name edited files', () => {
  const ui = dashboard();
  const run = code => JSON.parse(JSON.stringify(vm.runInContext(code, ui.context)));
  assert.deepEqual(run('editorPoint({ left: 10, top: 20, width: 200, height: 100 }, 110, 70)'), [0.5, 0.5]);
  assert.deepEqual(run('editorPoint({ left: 10, top: 20, width: 200, height: 100 }, -50, 500)'), [0, 1]);
  assert.equal(run("editorFinishShape({ type: 'rect', x0: 0.5, y0: 0.5, x1: 0.501, y1: 0.501 }, 1000, 1000)"), null);
  assert.deepEqual(run("editorFinishShape({ type: 'arrow', x0: 0.1, y0: 0.1, x1: 0.4, y1: 0.4 }, 1000, 1000)"),
    { type: 'arrow', x0: 0.1, y0: 0.1, x1: 0.4, y1: 0.4 });
  assert.deepEqual(run("editorFinishShape({ type: 'marker', x: 0.2, y: 0.2 }, 1000, 1000)"), { type: 'marker', x: 0.2, y: 0.2 });
  // The arrow head sits behind the tip, symmetric around the shaft.
  const [a, b] = run('editorArrowHead(0, 0, 100, 0, 10)');
  assert.ok(a[0] < 100 && b[0] < 100);
  assert.ok(Math.abs(a[1] + b[1]) < 1e-9 && a[1] !== b[1]);
  // Stroke width follows the long edge so marks survive the downscale to the upload size.
  assert.ok(run('editorStrokeWidth(2048, 1000)') > run('editorStrokeWidth(400, 200)'));
  assert.equal(run("editedImageName('shot.PNG', 'image/png')"), 'shot-marked.png');
  assert.equal(run("editedImageName('photo.heic', 'image/jpeg')"), 'photo-marked.jpg');
  assert.equal(run("editedImageName('shot-marked.png', 'image/png')"), 'shot-marked.png');
});

test('annotations draw a halo under every stroke and number markers in the order they were placed', () => {
  const ui = dashboard();
  const { ctx, calls } = recordingContext();
  ui.context.drawEditorShapes(ctx, [
    { type: 'marker', x: 0.1, y: 0.1 },
    { type: 'rect', x0: 0.2, y0: 0.2, x1: 0.6, y1: 0.6 },
    { type: 'pen', pts: [[0.1, 0.9], [0.2, 0.8], [0.3, 0.9]] },
    { type: 'arrow', x0: 0.5, y0: 0.5, x1: 0.9, y1: 0.9 },
    { type: 'marker', x: 0.8, y: 0.2 },
  ], 1000, 500);
  assert.deepEqual(calls.filter(c => c[0] === 'fillText').map(c => c[1]), ['1', '2']);
  assert.equal(calls.filter(c => c[0] === 'stroke').length, 3 * 2 + 2); // halo + ink per line, ring per marker
  const strokeStyles = calls.filter(c => c[0] === 'set' && c[1] === 'strokeStyle').map(c => c[2]);
  assert.ok(strokeStyles.includes('#ff2d2d') && strokeStyles.some(s => s.startsWith('rgba(255, 255, 255')));
});

test('annotating an attachment re-uploads the marked image, keeps the original, and can restore it', async () => {
  const uploads = [];
  const exported = [];
  const answers = { confirm: true };
  const canvasCtx = recordingContext();
  const ui = dashboard({
    window: { confirm: () => answers.confirm },
    globals: {
      URLSearchParams,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      createImageBitmap: async () => ({ width: 4000, height: 2000, close() {} }),
      File: class { constructor(parts, name, opts) { this.name = name; this.type = opts.type; this.size = parts[0].size; this.parts = parts; } },
    },
    document: {
      createElement() {
        return {
          width: 0, height: 0,
          getContext: () => canvasCtx.ctx,
          toBlob(cb, type, quality) { exported.push({ type, quality }); cb({ size: 321 }); },
        };
      },
    },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      if (url === '/api/upload') {
        const body = JSON.parse(options.body);
        uploads.push(body.data);
        return response({ ok: true, id: `id-${uploads.length}` });
      }
      return response({ ok: true });
    },
  });
  const prepared = [];
  ui.context.prepareImage = async file => { prepared.push(file.name); return file; };
  ui.context.blobToBase64 = async blob => `b64-${blob.name}`;
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();
  const el = id => ui.elements.get(id);
  const canvas = el('img-editor-canvas');
  canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 200, height: 100 });
  canvas.getContext = () => canvasCtx.ctx;
  canvas.setPointerCapture = () => {};
  canvas.releasePointerCapture = () => {};
  el('img-editor-stage').getBoundingClientRect = () => ({ width: 224, height: 124 });
  const chips = () => el('sheet-attachments').innerHTML;
  const chipKey = () => chips().match(/data-key="([^"]+)"/)[1];
  const drag = (from, to) => {
    const base = { pointerId: 1, button: 0, preventDefault() {} };
    canvas.listeners.pointerdown({ ...base, clientX: from[0], clientY: from[1] });
    canvas.listeners.pointermove({ ...base, clientX: to[0], clientY: to[1] });
    canvas.listeners.pointerup({ ...base, clientX: to[0], clientY: to[1] });
  };
  const clickChipEdit = () => el('sheet-attachments').listeners.click({
    target: { closest: sel => (sel === '.attachment[data-key]' ? { dataset: { key: chipKey() } } : sel === '[data-edit]' ? {} : null) },
  });

  el('sheet-file').files = [imageFile('photo.jpg'), imageFile('anim.gif', 'image/gif')];
  el('sheet-file').listeners.change();
  await flush();
  assert.deepEqual(uploads.sort(), ['b64-anim.gif', 'b64-photo.jpg']);
  assert.equal((chips().match(/data-edit/g) || []).length, 1, 'only the still image can be annotated');
  uploads.length = 0;

  // Draw a box and a numbered marker, then finish.
  clickChipEdit();
  await flush();
  assert.equal(el('img-editor').hidden, false);
  assert.equal(canvas.width, 200);
  assert.equal(el('img-editor-undo').disabled, true);
  el('img-editor-tools').listeners.click({ target: { closest: () => ({ dataset: { tool: 'rect' } }) } });
  drag([20, 20], [120, 70]);
  el('img-editor-tools').listeners.click({ target: { closest: () => ({ dataset: { tool: 'marker' } }) } });
  drag([30, 30], [30, 30]);
  assert.equal(el('img-editor-undo').disabled, false);
  assert.match(el('img-editor-hint').textContent, /編號/);
  assert.equal(vm.runInContext('currentEditorShapes().length', ui.context), 2);
  el('img-editor-undo').listeners.click();
  assert.equal(vm.runInContext('currentEditorShapes().length', ui.context), 1);
  el('img-editor-tools').listeners.click({ target: { closest: () => ({ dataset: { tool: 'arrow' } }) } });
  drag([100, 10], [101, 10]); // too short to be an arrow
  assert.equal(vm.runInContext('currentEditorShapes().length', ui.context), 1);
  await el('img-editor-done').listeners.click();
  await flush();
  assert.equal(el('img-editor').hidden, true);
  assert.deepEqual(uploads, ['b64-photo-marked.jpg']);
  assert.deepEqual(prepared.sort(), ['anim.gif', 'photo.jpg'], 'the flattened image is not re-encoded a second time');
  assert.deepEqual(exported, [{ type: 'image/jpeg', quality: 0.92 }]);
  assert.match(chips(), /attachment-edit on/);
  assert.match(chips(), /blob:photo-marked\.jpg/);
  uploads.length = 0;

  // Re-opening keeps the box editable; discarding unsaved changes asks first.
  clickChipEdit();
  await flush();
  assert.equal(vm.runInContext('currentEditorShapes().length', ui.context), 1);
  el('img-editor-tools').listeners.click({ target: { closest: () => ({ dataset: { tool: 'pen' } }) } });
  drag([10, 10], [60, 60]);
  answers.confirm = false;
  el('img-editor-cancel').listeners.click();
  assert.equal(el('img-editor').hidden, false, 'declining the prompt keeps the editor open');
  answers.confirm = true;
  el('img-editor-cancel').listeners.click();
  assert.equal(el('img-editor').hidden, true);
  assert.deepEqual(uploads, [], 'cancelling uploads nothing');

  // Clearing every mark goes back to the file as it was picked.
  clickChipEdit();
  await flush();
  el('img-editor-clear').listeners.click();
  assert.equal(el('img-editor-clear').disabled, true);
  el('img-editor-undo').listeners.click();
  assert.equal(el('img-editor-clear').disabled, false);
  el('img-editor-clear').listeners.click();
  await el('img-editor-done').listeners.click();
  await flush();
  assert.deepEqual(uploads, ['b64-photo.jpg']);
  assert.deepEqual(prepared.sort(), ['anim.gif', 'photo.jpg', 'photo.jpg'], 'the restored original goes through the normal pipeline');
  assert.doesNotMatch(chips(), /attachment-edit on/);
});

async function annotationSetup(overrides = {}) {
  const ctx = recordingContext();
  const ui = dashboard({
    ...overrides,
    globals: {
      URLSearchParams,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      createImageBitmap: async () => ({ width: 100, height: 100, close() {} }),
      File: class { constructor(parts, name, opts) { this.name = name; this.type = opts.type; this.size = 1; } },
      ...(overrides.globals || {}),
    },
    document: { createElement: () => ({ width: 0, height: 0, getContext: () => ctx.ctx, toBlob: cb => cb({ size: 1 }) }) },
    fetchRequest: async (url) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      if (url === '/api/upload') return response({ ok: true, id: 'id-1' });
      return response({ ok: true });
    },
  });
  ui.context.prepareImage = async file => file;
  ui.context.blobToBase64 = async blob => `b64-${blob.name}`;
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();
  const el = id => ui.elements.get(id);
  const canvas = el('img-editor-canvas');
  canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 100, height: 100 });
  canvas.getContext = () => ctx.ctx;
  canvas.setPointerCapture = () => {};
  canvas.releasePointerCapture = () => {};
  el('img-editor-stage').getBoundingClientRect = () => ({ width: 124, height: 124 });
  el('sheet-file').files = [imageFile('photo.jpg')];
  el('sheet-file').listeners.change();
  await flush();
  const key = el('sheet-attachments').innerHTML.match(/data-key="([^"]+)"/)[1];
  const run = code => vm.runInContext(code, ui.context);
  const drawBox = () => {
    const base = { pointerId: 1, button: 0, preventDefault() {} };
    el('img-editor-tools').listeners.click({ target: { closest: () => ({ dataset: { tool: 'rect' } }) } });
    canvas.listeners.pointerdown({ ...base, clientX: 10, clientY: 10 });
    canvas.listeners.pointermove({ ...base, clientX: 80, clientY: 80 });
    canvas.listeners.pointerup({ ...base, clientX: 80, clientY: 80 });
  };
  const openEditor = async () => { ui.context.openImageEditor(key); await flush(); };
  return { ui, el, key, run, drawBox, openEditor };
}

test('closing the editor recomputes what lies beneath instead of restoring a stale inert snapshot', async () => {
  const t = await annotationSetup({ window: { confirm: () => true } });
  t.run('readerOpen = true');
  t.el('sheet-root').inert = true; // the reader keeps the sheet inert while it is showing
  await t.openEditor();
  assert.equal(t.el('att-viewer').inert, true);
  assert.equal(t.el('reader-root').inert, true);
  t.run('readerOpen = false'); // the reader goes away (Back) while the editor is still up
  t.ui.elements.get('img-editor-cancel').listeners.click();
  assert.equal(t.el('img-editor').hidden, true);
  assert.equal(t.el('sheet-root').inert, false, 'the sheet must not stay dead after the reader closed');
  assert.equal(t.el('reader-root').inert, false);
  assert.equal(t.el('att-viewer').inert, false);
});

test('a failed or interrupted 完成 keeps the editor and the user\'s marks', async () => {
  const t = await annotationSetup({ window: { confirm: () => true } });
  await t.openEditor();
  t.drawBox();
  t.run('sheetOpen = false'); // e.g. the agent vanished, so the edit cannot be applied
  await t.el('img-editor-done').listeners.click();
  await flush();
  assert.equal(t.el('img-editor').hidden, false, 'the editor stays open');
  assert.equal(t.run('currentEditorShapes().length'), 1, 'and the marks survive');
  assert.match(t.el('app-toast-text').textContent, /無法套用標註/);
  assert.equal(t.el('img-editor-done').disabled, false, 'controls are usable again');
});

test('controls are locked while the marked image is being exported', async () => {
  const t = await annotationSetup({ window: { confirm: () => true } });
  await t.openEditor();
  t.drawBox();
  let release;
  t.ui.context.renderEditedBlob = () => new Promise(resolve => { release = () => resolve({ size: 1 }); });
  const done = t.el('img-editor-done').listeners.click();
  assert.equal(t.el('img-editor-cancel').disabled, true);
  assert.equal(t.el('img-editor-done').disabled, true);
  t.el('img-editor-cancel').listeners.click();
  t.ui.document.listeners.keydown({ key: 'Escape', preventDefault() {} });
  t.el('img-editor-undo').listeners.click();
  assert.equal(t.el('img-editor').hidden, false, 'Cancel and Escape are ignored mid-export');
  assert.equal(t.run('currentEditorShapes().length'), 1, 'Undo is ignored mid-export');
  release();
  await done;
  await flush();
  assert.equal(t.el('img-editor').hidden, true);
  assert.match(t.el('sheet-attachments').innerHTML, /attachment-edit on/);
});

test('system Back while annotating cancels the editor and leaves the sheet open', async () => {
  const browser = fakeBrowser();
  const answers = { confirm: false };
  browser.window.confirm = () => answers.confirm;
  const t = await annotationSetup({ window: browser.window });
  const editorOnTop = () => browser.state.hist[browser.state.hist.length - 1]?.attnEditor === 1;
  assert.equal(t.run('sheetOpen'), true);
  await t.openEditor();
  assert.equal(editorOnTop(), true, 'the editor owns a history entry');
  t.drawBox();

  browser.window.history.back();
  await flush();
  assert.equal(t.el('img-editor').hidden, false, 'declining the discard prompt keeps the editor');
  assert.equal(t.run('currentEditorShapes().length'), 1);
  assert.equal(editorOnTop(), true, 'and the history entry is put back');

  answers.confirm = true;
  browser.window.history.back();
  await flush();
  assert.equal(t.el('img-editor').hidden, true);
  assert.equal(t.run('sheetOpen'), true, 'the sheet underneath is untouched');
  assert.equal(editorOnTop(), false);

  // Closing normally pops the entry it pushed, and that pop must not route anywhere.
  await t.openEditor();
  assert.equal(editorOnTop(), true);
  t.el('img-editor-cancel').listeners.click();
  await flush();
  assert.equal(t.el('img-editor').hidden, true);
  assert.equal(editorOnTop(), false);
  assert.equal(t.run('sheetOpen'), true);
});

test('Escape closes only the annotation editor and leaves the lightbox open', async () => {
  const ui = dashboard({
    globals: {
      URLSearchParams,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      createImageBitmap: async () => ({ width: 100, height: 100, close() {} }),
    },
    document: { createElement: () => ({ width: 0, height: 0, getContext: () => recordingContext().ctx, toBlob: cb => cb({ size: 1 }) }) },
    fetchRequest: async (url) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/draft')) return response({ ok: true, draft: { text: '', attachments: [], updated_at: 0 } });
      if (url === '/api/upload') return response({ ok: true, id: 'id-1' });
      return response({ ok: true });
    },
    window: { confirm: () => true },
  });
  ui.context.prepareImage = async file => file;
  ui.context.blobToBase64 = async blob => `b64-${blob.name}`;
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  await flush();
  const el = id => ui.elements.get(id);
  const canvas = el('img-editor-canvas');
  canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 100, height: 100 });
  canvas.getContext = () => recordingContext().ctx;
  el('img-editor-stage').getBoundingClientRect = () => ({ width: 124, height: 124 });
  el('sheet-file').files = [imageFile('photo.jpg')];
  el('sheet-file').listeners.change();
  await flush();
  const key = el('sheet-attachments').innerHTML.match(/data-key="([^"]+)"/)[1];
  el('sheet-attachments').listeners.click({ target: { closest: sel => (sel === '.attachment[data-key]' ? { dataset: { key } } : null) } });
  assert.equal(el('att-viewer').hidden, false);
  assert.equal(el('att-viewer-edit').hidden, false, 'the lightbox offers 標註 for composer images');
  el('att-viewer-edit').listeners.click();
  await flush();
  assert.equal(el('img-editor').hidden, false);
  let prevented = false;
  ui.document.listeners.keydown({ key: 'Escape', preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(el('img-editor').hidden, true);
  assert.equal(el('att-viewer').hidden, false);
});

// ---- upload shrinking: dedupe against what the host already stores, raw bodies, base64 fallback ----
function rawUploadHarness({ probe = async () => response({ ok: true, found: false }), raw } = {}) {
  const { createHash, webcrypto } = require('node:crypto');
  const calls = [];
  let prepared = 0;
  const ui = dashboard({
    rawUploads: true,
    globals: {
      crypto: webcrypto,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} },
      FileReader: class {
        readAsDataURL(blob) {
          this.result = `data:application/octet-stream;base64,${Buffer.from(blob.name).toString('base64')}`;
          queueMicrotask(() => this.onload && this.onload());
        }
      },
    },
    fetchRequest: async (url, options) => {
      calls.push({ url, options });
      if (url === '/api/preview') return new Promise(() => {});
      if (url === '/api/upload/probe') return probe(JSON.parse(options.body), url);
      if (url.startsWith('/api/upload-bin?')) return raw(url, options);
      if (url === '/api/upload') return response({ ok: true, id: 'c'.repeat(32) + '.txt', bytes: 3 });
      return response({ ok: true });
    },
  });
  ui.context.prepareImage = async file => { prepared += 1; return file; };
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  const readable = (name, text, type) => {
    const buf = Buffer.from(text);
    return { name, type, size: buf.length, lastModified: 0, buf,
      async arrayBuffer() { return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength); } };
  };
  const settle = async () => { for (let i = 0; i < 20; i += 1) await flush(); };
  const add = async file => { ui.context.addAttachments([file]); await settle(); };
  const state = () => JSON.parse(vm.runInContext(
    'JSON.stringify(attachments.map(a => ({ status: a.status, uploadId: a.uploadId, sha256: a.sha256, rawSha256: a.rawSha256, size: a.size })))',
    ui.context));
  const sha = text => createHash('sha256').update(text).digest('hex');
  return { ui, calls, readable, add, state, sha, prepared: () => prepared,
    urls: () => calls.map(call => call.url).filter(url => url.startsWith('/api/upload')) };
}

test('a file the host already stores is attached without sending it again', async () => {
  const stored = { ok: true, found: true, id: 'b'.repeat(32) + '.jpg', bytes: 7, sha256: 'e'.repeat(64) };
  const t = rawUploadHarness({ probe: async () => response(stored) });
  await t.add(t.readable('shot.jpg', 'pixels!', 'image/jpeg'));
  assert.deepEqual(t.urls(), ['/api/upload/probe']);
  assert.equal(t.prepared(), 0, 'no decode/re-encode for a file that is already there');
  assert.deepEqual(t.state(), [{ status: 'ready', uploadId: stored.id, sha256: stored.sha256, rawSha256: t.sha('pixels!'), size: 7 }]);
  const probeBody = JSON.parse(t.calls.find(call => call.url === '/api/upload/probe').options.body);
  assert.deepEqual(probeBody, { host: 'lab', pane: '%1', pid: '123', sha256: t.sha('pixels!'), kind: 'image' });
});

test('a probe miss uploads the picked bytes as a raw body and tells the host the original digest', async () => {
  const t = rawUploadHarness({ raw: async () => response({ ok: true, id: 'd'.repeat(32) + '.txt', bytes: 5, sha256: 'f'.repeat(64) }) });
  const file = t.readable('notes.txt', 'hello', 'text/plain');
  await t.add(file);
  const [, upload] = t.urls();
  assert.equal(upload, `/api/upload-bin?host=lab&pane=%251&pid=123&filename=notes.txt&raw_sha256=${t.sha('hello')}`);
  const sent = t.calls.find(call => call.url.startsWith('/api/upload-bin?')).options;
  assert.equal(sent.body, file, 'the file itself is the body: no base64 copy');
  assert.equal(sent.headers['Content-Type'], 'application/octet-stream');
  assert.equal(t.state()[0].status, 'ready');
});

test('a failing or malformed probe reply never blocks the upload', async () => {
  const replies = [
    async () => { throw new TypeError('Failed to fetch'); },
    async () => response({ ok: true, found: true, id: '../../etc/passwd', bytes: 5, sha256: 'e'.repeat(64) }),
    async () => response({ ok: true, found: true, id: 'b'.repeat(32) + '.txt', bytes: 0, sha256: 'e'.repeat(64) }),
    async () => response({ ok: false, error: 'boom' }, false),
  ];
  for (const probe of replies) {
    const t = rawUploadHarness({ probe, raw: async () => response({ ok: true, id: 'd'.repeat(32) + '.txt', bytes: 5 }) });
    await t.add(t.readable('notes.txt', 'hello', 'text/plain'));
    assert.equal(t.state()[0].uploadId, 'd'.repeat(32) + '.txt');
  }
});

test('a server without the raw route gets base64 JSON, and the page stops trying the raw route', async () => {
  const t = rawUploadHarness({ raw: async () => ({ ok: false, status: 404, json: async () => ({ ok: false, error: 'not found' }) }) });
  await t.add(t.readable('one.txt', 'first', 'text/plain'));
  await t.add(t.readable('two.txt', 'second', 'text/plain'));
  assert.deepEqual(t.urls().filter(url => url !== '/api/upload/probe').map(url => url.split('?')[0]),
    ['/api/upload-bin', '/api/upload', '/api/upload']);
  const legacy = t.calls.filter(call => call.url === '/api/upload').map(call => JSON.parse(call.options.body));
  assert.deepEqual(legacy.map(body => body.filename), ['one.txt', 'two.txt']);
  assert.equal(legacy[0].raw_sha256, t.sha('first'));
  assert.deepEqual(t.state().map(item => item.status), ['ready', 'ready']);
});

test('a 404 that names an unknown host does not switch the raw route off for the page', async () => {
  const t = rawUploadHarness({ raw: async () => ({ ok: false, status: 404, json: async () => ({ ok: false, error: 'unknown host gone-peer' }) }) });
  await t.add(t.readable('one.txt', 'first', 'text/plain'));
  await t.add(t.readable('two.txt', 'second', 'text/plain'));
  assert.deepEqual(t.urls().filter(url => url !== '/api/upload/probe').map(url => url.split('?')[0]), ['/api/upload-bin', '/api/upload-bin'],
    'no base64 JSON fallback for either upload');
  assert.deepEqual(t.state().map(item => item.status), ['error', 'error']);
});

test('the "attachment uploading" notice goes away when the file turns out to be stored already', async () => {
  const stored = { ok: true, found: true, id: 'b'.repeat(32) + '.txt', bytes: 5, sha256: 'e'.repeat(64) };
  const t = rawUploadHarness({ probe: async () => response(stored) });
  vm.runInContext("setSheetStatus(UPLOADING_NOTICE)", t.ui.context);
  assert.equal(vm.runInContext("document.getElementById('sheet-status').textContent", t.ui.context), '附件上傳中，請稍候再送出');
  await t.add(t.readable('notes.txt', 'hello', 'text/plain'));
  assert.equal(t.state()[0].status, 'ready');
  assert.equal(vm.runInContext("document.getElementById('sheet-status').textContent", t.ui.context), '');
});

// ---- video shrinking ----
const MB = 1024 * 1024;

test('video shrink plan: only worthwhile recordings are re-encoded, at 0.08 bits per pixel per frame', () => {
  const ui = dashboard();
  const plan = input => {
    const result = ui.context.planVideoShrink({ size: 6 * MB, width: 1280, height: 720, fps: 24, bitrate: 6e6, ...input });
    return result && JSON.parse(JSON.stringify(result));
  };
  assert.deepEqual(plan({}), { bitrate: Math.round(1280 * 720 * 24 * 0.08) }, 'bitrate follows pixels x fps');
  assert.equal(plan({ size: 1 * MB }), null, 'small files are not worth the work');
  assert.equal(plan({ size: 501 * MB }), null, 'beyond the source cap');
  assert.equal(plan({ width: 0 }), null);
  assert.equal(plan({ bitrate: 1.5e6 }), null, 'a source already near the target has nothing to give');
  assert.equal(plan({ bitrate: 2.2e6 }), null, 'just inside the lean threshold (1.25 x 1,769,472 = 2,211,840) is left alone');
  assert.deepEqual(plan({ bitrate: 2.3e6 }), { bitrate: 1769472 }, 'just above it is re-encoded');
  assert.deepEqual(plan({ bitrate: Infinity }), { bitrate: 1769472 }, 'unknown source bitrate: try, and let the size check decide');
  assert.deepEqual(plan({ width: 3840, height: 2160, fps: 60, bitrate: 40e6 }),
    { bitrate: Math.round(1920 * 1080 * 30 * 0.08), width: 1920, height: 1080, frameRate: 30 }, '4K60 becomes 1080p30');
  assert.deepEqual(plan({ width: 1080, height: 1920, fps: 30, bitrate: 17e6 }), { bitrate: Math.round(1080 * 1920 * 30 * 0.08) },
    'portrait phone video at 1080p keeps its size');
  assert.deepEqual(plan({ width: 2161, height: 3841, fps: 30, bitrate: 3e6 }).width % 2, 0, 'scaled dimensions stay even');
  assert.deepEqual(plan({ bitrate: 1.5e6, fps: 60 }), { bitrate: Math.round(1280 * 720 * 30 * 0.08), frameRate: 30 },
    'a lean 60 fps source still gets its frame rate capped');
});

function videoHarness(options = {}) {
  const record = { progress: [] };
  const lib = (() => {
    const { width = 1280, height = 720, fps = 24, bitrate = 6e6, canDecode = true, canEncode = true, valid = true, discarded = [],
      outBytes = 1000, throws = null, noTrack = false, hdr = false } = options.converter || {};
    class Input {
      constructor(opts) { record.input = opts; }
      async getPrimaryVideoTrack() {
        return noTrack ? null : { displayWidth: width, displayHeight: height, canDecode: async () => canDecode, hasHighDynamicRange: async () => hdr,
          computePacketStats: async () => ({ averagePacketRate: fps, averageBitrate: bitrate }) };
      }
      dispose() { record.disposed = true; }
    }
    class Conversion {
      static async init(opts) { record.conversion = opts; const c = new Conversion(); c.isValid = valid; c.discardedTracks = discarded; return c; }
      async execute() { if (throws) throw throws; this.onProgress(0.25, 1); this.onProgress(1, 4); record.executed = true; }
      async cancel() { record.cancelled = (record.cancelled || 0) + 1; }
    }
    const format = class {};
    return { Input, Conversion, BlobSource: class { constructor(file) { this.file = file; } }, Output: class { constructor(o) { this.target = o.target; } },
      BufferTarget: class { constructor() { this.buffer = new ArrayBuffer(outBytes); } },
      Mp4OutputFormat: format, Mp4InputFormat: format, QuickTimeInputFormat: format, WebMInputFormat: format, MatroskaInputFormat: format,
      canEncodeVideo: async (codec, dims) => { record.canEncode = [codec, dims]; return canEncode; } };
  })();
  const ui = dashboard({
    globals: { VideoEncoder: options.noEncoder ? undefined : function VideoEncoder() {}, Blob, console: { warn: (...args) => { record.warned = args.join(' '); } } },
  });
  ui.context.loadVideoConverter = options.loadFails ? async () => { throw new Error('offline'); } : async () => lib;
  const file = { name: 'clip.mov', type: 'video/quicktime', size: options.size || 6 * MB };
  const run = (abort = () => false) => ui.context.shrinkVideo(file, { onProgress: p => record.progress.push(p), shouldAbort: abort });
  return { run, file, record, ui };
}

test('a recording is re-encoded to H.264 at the planned bitrate with its audio left alone', async () => {
  const t = videoHarness();
  const out = await t.run();
  assert.notEqual(out, t.file);
  assert.equal(out.type, 'video/mp4');
  assert.equal(out.size, 1000);
  const video = JSON.parse(JSON.stringify(t.record.conversion.video));
  assert.deepEqual(video, { codec: 'avc', bitrate: Math.round(1280 * 720 * 24 * 0.08) });
  assert.equal('audio' in t.record.conversion, false, 'no audio options: mediabunny copies the audio packets as they are');
  assert.deepEqual(JSON.parse(JSON.stringify(t.record.conversion.tags)), {}, 'no tags: the input\'s title / location must not be copied over');
  assert.deepEqual(t.record.progress, [0.25, 1]);
  assert.equal(t.record.disposed, true);
  assert.equal(t.record.cancelled, undefined);
  assert.equal(t.record.canEncode[0], 'avc');
});

test('anything doubtful about a video shrink sends the original instead', async () => {
  const cases = {
    'no WebCodecs (plain-HTTP page, old browser)': { noEncoder: true },
    'converter fails to load': { loadFails: true },
    'no video track': { converter: { noTrack: true } },
    'cannot decode the source': { converter: { canDecode: false } },
    'HDR source (8-bit H.264 would wash it out)': { converter: { hdr: true } },
    'source already lean': { converter: { bitrate: 1.5e6 } },
    'cannot encode at the planned size': { converter: { canEncode: false } },
    'conversion is not valid': { converter: { valid: false } },
    'a track would be dropped': { converter: { discarded: [{ reason: 'undecodable_source_codec' }] } },
    'encoding throws': { converter: { throws: new Error('encoder crashed') } },
    'result is not clearly smaller (over 80%)': { converter: { outBytes: 5 * MB } },
    'empty result': { converter: { outBytes: 0 } },
    'too small to bother': { size: 1 * MB },
  };
  for (const [name, options] of Object.entries(cases)) {
    const t = videoHarness(options);
    assert.equal(await t.run(), t.file, name);
  }
  const crashed = videoHarness({ converter: { throws: new Error('encoder crashed') } });
  await crashed.run();
  assert.match(crashed.record.warned, /encoder crashed/, 'a failed shrink is logged, not swallowed');
});

test('removing the attachment mid-conversion cancels the encoder and discards the result', async () => {
  const t = videoHarness();
  assert.equal(await t.run(() => true), t.file);
  assert.ok(t.record.cancelled >= 1);
});

test('an uploaded recording is compressed first, shown with its progress, sent as .mp4, and its sizes are reported', async () => {
  const { webcrypto } = require('node:crypto');
  const phases = [];
  const uploads = [];
  const ui = dashboard({
    rawUploads: true,
    globals: { crypto: webcrypto, VideoEncoder: function VideoEncoder() {}, Blob, console,
      URL: { createObjectURL: f => `blob:${f.name}`, revokeObjectURL() {} } },
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return new Promise(() => {});
      if (url.startsWith('/api/upload-bin?')) { uploads.push({ url, body: options.body }); return response({ ok: true, id: 'a'.repeat(32) + '.mp4', bytes: 900 }); }
      return response({ ok: true, found: false });
    },
  });
  const original = { name: 'Screen Recording.MOV', type: 'video/quicktime', size: 6 * MB, lastModified: 0 };
  const shrunk = { size: 900, type: 'video/mp4' };
  ui.context.shrinkVideo = async (file, { onProgress }) => {
    assert.equal(file, original);
    phases.push(JSON.parse(vm.runInContext('JSON.stringify(attachments.map(a => [a.status, a.uploadPhase, a.progress]))', ui.context)));
    onProgress(0.504);
    phases.push(JSON.parse(vm.runInContext('JSON.stringify(attachments.map(a => [a.status, a.uploadPhase, a.progress]))', ui.context)));
    return shrunk;
  };
  const current = agent('lab', 'WAIT');
  ui.render({ agents: [current] });
  ui.open(current);
  ui.context.addAttachments([original]);
  for (let i = 0; i < 20; i += 1) await flush();
  assert.deepEqual(phases, [[['uploading', 'compressing', null]], [['uploading', 'compressing', 50]]]);
  assert.equal(uploads.length, 1);
  assert.match(uploads[0].url, /filename=Screen%20Recording\.mp4(&|$)/);
  assert.equal(uploads[0].body, shrunk);
  const [item] = JSON.parse(vm.runInContext('JSON.stringify(attachments.map(a => ({ status: a.status, size: a.size, shrunkFrom: a.shrunkFrom })))', ui.context));
  assert.deepEqual(item, { status: 'ready', size: 900, shrunkFrom: 6 * MB });
  assert.match(ui.elements.get('sheet-attachments').innerHTML, /已壓縮 6\.0 MB → 900 B/);
  const label = ui.context.attachmentProgressMeta({ uploadPhase: 'compressing', progress: 42.4 });
  assert.deepEqual([label.shortLabel, label.pillLabel, label.percent, label.indeterminate], ['壓縮 42%', '壓縮影片 42%', 42, false]);
  assert.equal(ui.context.attachmentProgressMeta({ uploadPhase: 'compressing', progress: null }).indeterminate, true);
});

test('the file extension follows the shrunk container', () => {
  const ui = dashboard();
  for (const [name, expected] of [['a.mov', 'a.mp4'], ['Screen Recording.MOV', 'Screen Recording.mp4'], ['v', 'v.mp4'], ['x.tar.mkv', 'x.tar.mp4'], ['', 'video.mp4'], ['.mov', 'video.mp4']]) {
    assert.equal(ui.context.withMp4Extension(name), expected, name);
  }
});

// ---- lossless image shrinking ----
function jpegSegment(marker, payload) {
  const length = payload.length + 2;
  return [0xff, marker, length >> 8, length & 0xff, ...payload];
}
function exifPayload(orientation, { big = false } = {}) {
  // "Exif\0\0" + TIFF header + one IFD with a single Orientation entry
  const u16 = value => (big ? [value >> 8, value & 0xff] : [value & 0xff, value >> 8]);
  const u32 = value => (big ? [0, 0, value >> 8, value & 0xff] : [value & 0xff, value >> 8, 0, 0]);
  const tiff = [...(big ? [0x4d, 0x4d] : [0x49, 0x49]), ...u16(42), ...u32(8), ...u16(1), ...u16(0x0112), ...u16(3), ...u32(1), ...u16(orientation), 0, 0, ...u32(0)];
  return [0x45, 0x78, 0x69, 0x66, 0, 0, ...tiff];
}
const SCAN_DATA = [0x12, 0xff, 0x00, 0x34, 0xff, 0xd0, 0x56, 0xff, 0x00, 0xff, 0xd1, 0x78]; // stuffed 0xFF00 and restart markers
function fakeJpeg({ app1, extra = [], trailing = [] }) {
  return [0xff, 0xd8, ...jpegSegment(0xe0, [0x4a, 0x46, 0x49, 0x46, 0]), ...(app1 || []), ...extra,
    ...jpegSegment(0xdb, [0, 1, 2, 3]), ...jpegSegment(0xc0, [8, 0, 1, 0, 1, 1, 1, 0x11, 0]),
    ...jpegSegment(0xda, [1, 1, 0, 0, 0x3f, 0]), ...SCAN_DATA, 0xff, 0xd9, ...trailing];
}
const asArray = value => (value ? Array.from(value) : value);

test('stripping a JPEG removes Exif/GPS, Photoshop data, comments and trailing bytes but never touches the image data', () => {
  const ui = dashboard();
  const strip = bytes => asArray(ui.context.stripJpegMetadata(new Uint8Array(bytes)));
  const bare = fakeJpeg({});
  const dirty = fakeJpeg({
    app1: jpegSegment(0xe1, exifPayload(1)),
    extra: [...jpegSegment(0xfe, [0x68, 0x69]), ...jpegSegment(0xed, [0x50, 0x68, 0x6f]), ...jpegSegment(0xe1, [0x68, 0x74, 0x74, 0x70, 0x3a, 0x2f, 0x2f])],
    trailing: [0xde, 0xad, 0xbe, 0xef],
  });
  assert.deepEqual(strip(dirty), bare.filter(() => true), 'identical to the same JPEG made without any metadata');
  assert.deepEqual(strip(bare), bare, 'a clean JPEG comes back unchanged');
  assert.deepEqual(strip(fakeJpeg({ app1: jpegSegment(0xe1, exifPayload(1, { big: true })) })), bare, 'big-endian Exif');
  assert.deepEqual(strip(fakeJpeg({ app1: jpegSegment(0xe1, exifPayload(0 + 1)) })).slice(-14), [...SCAN_DATA, 0xff, 0xd9], 'stuffed 0xFF00 and restart markers survive');
  const exifNoOrientation = [0x45, 0x78, 0x69, 0x66, 0, 0, 0x49, 0x49, 42, 0, 8, 0, 0, 0, 0, 0, 0, 0, 0, 0];
  assert.deepEqual(strip(fakeJpeg({ app1: jpegSegment(0xe1, exifNoOrientation) })), bare, 'Exif without an orientation tag');
});

test('a JPEG that needs rotating or cannot be parsed is left to the re-encode path', () => {
  const ui = dashboard();
  const strip = bytes => ui.context.stripJpegMetadata(new Uint8Array(bytes));
  for (const orientation of [2, 3, 6, 8]) {
    assert.equal(strip(fakeJpeg({ app1: jpegSegment(0xe1, exifPayload(orientation)) })), null, `orientation ${orientation}`);
  }
  const mpf = jpegSegment(0xe2, [0x4d, 0x50, 0x46, 0, 1, 2, 3]);
  assert.equal(strip(fakeJpeg({ extra: mpf })), null, 'multi-picture files carry offsets we cannot rewrite');
  assert.equal(strip([0x89, 0x50, 0x4e, 0x47]), null, 'not a JPEG');
  assert.equal(strip(fakeJpeg({}).slice(0, 20)), null, 'truncated');
  assert.equal(strip(fakeJpeg({}).slice(0, -2)), null, 'no end-of-image marker');
  assert.equal(strip([0xff, 0xd8, 0xff, 0xe1, 0xff, 0xff, 1, 2]), null, 'segment longer than the file');
  assert.equal(ui.context.stripJpegMetadata(null), null);
  const ascii = text => [...text].map(char => char.charCodeAt(0));
  const keepsIcc = fakeJpeg({ extra: [...jpegSegment(0xe2, [...ascii('ICC_PROFILE\0'), 1, 2, 3]), ...jpegSegment(0xee, [...ascii('Adobe'), 0, 100, 0, 0, 0, 0, 1])] });
  assert.deepEqual(asArray(strip(keepsIcc)), keepsIcc, 'the ICC colour profile and the Adobe colour transform stay (colours would shift without them)');
  const vendorData = [...jpegSegment(0xe3, [1, 2, 3]), ...jpegSegment(0xeb, ascii('JUMBF')), ...jpegSegment(0xef, [9]), ...jpegSegment(0xe2, ascii('FPXR\0junk')), ...jpegSegment(0xe0, ascii('Unknown'))];
  assert.deepEqual(asArray(strip(fakeJpeg({ extra: vendorData }))), fakeJpeg({}), 'unknown application segments go: only a short allowlist may stay');
});

function pngChunk(type, data = []) {
  const length = data.length;
  return [length >>> 24, (length >> 16) & 0xff, (length >> 8) & 0xff, length & 0xff, ...[...type].map(c => c.charCodeAt(0)), ...data, 0xc0, 0xff, 0xee, 0x00];
}
const PNG_SIGNATURE = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];

test('stripping a PNG drops text, Exif and time chunks and keeps every pixel chunk byte for byte', () => {
  const ui = dashboard();
  const head = [...PNG_SIGNATURE, ...pngChunk('IHDR', [0, 0, 0, 1, 0, 0, 0, 1, 8, 6, 0, 0, 0])];
  const before = [...pngChunk('gAMA', [0, 1, 134, 160]), ...pngChunk('iCCP', [1, 2])];
  const after = [...pngChunk('tRNS', [9]), ...pngChunk('IDAT', [1, 2, 3, 4]), ...pngChunk('IEND')];
  const pixels = [...before, ...after];
  const dirty = [...head, ...pngChunk('tEXt', [0x41, 0, 0x42]), ...pngChunk('tIME', [0, 0, 0, 0, 0, 0, 0]),
    ...before, ...pngChunk('iTXt', [3]), ...pngChunk('zTXt', [4]), ...after];
  const strip = bytes => asArray(ui.context.stripPngMetadata(new Uint8Array(bytes)));
  assert.deepEqual(strip(dirty), [...head, ...pixels]);
  const xtra = pngChunk('XTRA', [5]);
  const noisy = [...head, ...pngChunk('prVt', [1, 2]), ...before, ...pngChunk('vpAg', [3]), ...xtra, ...pngChunk('tIME', [0, 0, 0, 0, 0, 0, 0]), ...after];
  assert.deepEqual(strip(noisy), [...head, ...before, ...xtra, ...after],
    'unknown optional chunks go; an unknown critical chunk (upper-case first letter) is kept because the picture may need it');
  assert.deepEqual(strip([...head, ...pixels]), [...head, ...pixels]);
  assert.equal(ui.context.stripPngMetadata(new Uint8Array([...head, ...before, ...pngChunk('IDAT', [1])])), null, 'no IEND');
  assert.equal(ui.context.stripPngMetadata(new Uint8Array([...head, ...pngChunk('IDAT', [1, 2, 3]).slice(0, 9)])), null, 'chunk longer than the data');
  assert.equal(ui.context.stripPngMetadata(new Uint8Array(40)), null, 'bad signature');
  assert.equal(strip([...head, ...pngChunk('eXIf', [1, 2]), ...pixels]), null, 'Exif may hold a rotation only the canvas path applies');
  assert.equal(ui.context.stripPngMetadata(null), null);
});

test('new work model picker shows curated recent + featured models, expands on demand, remembers per-project prefs, and submits overrides', async () => {
  const calls = [];
  const catalog = {
    claude: {
      agent: 'claude', default_model: 'sonnet', default_effort: 'high',
      effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], hot_switch: true,
      models: [
        { id: 'opus', label: 'Opus', efforts: ['low', 'medium', 'high', 'xhigh', 'max'], featured: true, recent: true },
        { id: 'sonnet', label: 'Sonnet', efforts: ['low', 'medium', 'high', 'xhigh', 'max'], featured: true, recent: false },
        { id: 'extra-model', label: 'Extra Hidden Model', efforts: [], featured: false, recent: false },
      ],
    },
    codex: {
      agent: 'codex', default_model: 'gpt-6-luna', effort_levels: ['low', 'high', 'max'], hot_switch: true,
      models: [
        { id: 'gpt-6-luna', label: 'GPT-6 Luna', efforts: ['low', 'high', 'max'], featured: true, recent: false },
      ],
    },
  };
  const ui = dashboard(async (url, opts) => {
    calls.push([url, opts]);
    if (url.startsWith('/api/work-options')) {
      return { ok: true, json: async () => ({
        ok: true, host: 'local', sessions: [{ id: '$1', name: 'main', attached: 1 }], default_session: '$1',
        projects: [{ path: '/proj/alpha', agent: 'claude', last_used: 100, pinned: false }],
        agents: [{ id: 'claude', label: 'Claude', available: true }, { id: 'codex', label: 'Codex', available: true }],
        default_agent: 'claude', model_catalog: catalog,
        project_prefs: { '/proj/alpha': { claude: { model: 'opus', effort: 'xhigh' }, codex: { model: 'gpt-6-luna', effort: 'max' } } },
      }) };
    }
    if (url.startsWith('/api/work/start')) return { ok: true, json: async () => ({ ok: true, host: 'local', pane: '%5', pid: '55' }) };
    return { ok: true, json: async () => ({ ok: true, accounts: [] }) };
  });
  vm.runInContext("workOpen=true;document.getElementById('work-host').value='local';document.getElementById('work-path').value='/proj/alpha'", ui.context);
  await ui.context.loadWorkOptions();
  // Saved per-project preference for claude loads automatically.
  assert.equal(ui.elements.get('work-model').value, 'opus');
  assert.equal(vm.runInContext('workEffort', ui.context), 'xhigh');
  // Curated default view shows recent + featured and collapses extra models behind "+ 顯示全部".
  const chipsHtml = ui.elements.get('work-model-chips').innerHTML;
  assert.match(chipsHtml, /Opus.*最近/);
  assert.doesNotMatch(chipsHtml, /Extra Hidden Model/);
  assert.match(chipsHtml, /\+ 顯示全部 3 個/);
  // Expanding reveals all models; picking a non-thinking model hides the effort row.
  ui.elements.get('work-model-chips').listeners.click({ target: { closest: s => (s === '[data-model-expand]' ? { dataset: { modelExpand: '1' } } : null) } });
  assert.match(ui.elements.get('work-model-chips').innerHTML, /Extra Hidden Model/);
  ui.elements.get('work-model-chips').listeners.click({ target: { closest: s => (s === '[data-model-pick]' ? { dataset: { modelPick: 'extra-model' }, disabled: false } : null) } });
  assert.equal(ui.elements.get('work-effort-row').hidden, true);
  // Switching agent loads that project's independent saved pref for codex.
  ui.elements.get('work-agents').listeners.click({ target: { closest: s => (s === '[data-work-agent]' ? { dataset: { workAgent: 'codex' }, disabled: false } : null) } });
  assert.equal(ui.elements.get('work-model').value, 'gpt-6-luna');
  assert.equal(vm.runInContext('workEffort', ui.context), 'max');
  await ui.context.startWork({ preventDefault() {} });
  const body = JSON.parse(calls.find(([url]) => url === '/api/work/start')[1].body);
  assert.equal(body.agent, 'codex');
  assert.equal(body.model, 'gpt-6-luna');
  assert.equal(body.effort, 'max');
});

test('card sheet model chip lazily loads catalog, enforces state locks, and hot-switches via /api/switch-model', async () => {
  const calls = [];
  const ui = dashboard(async (url, opts) => {
    calls.push([url, opts]);
    if (url.startsWith('/api/work-models')) {
      return { ok: true, json: async () => ({
        ok: true, host: 'local',
        catalog: {
          claude: {
            agent: 'claude', effort_levels: ['low', 'medium', 'high', 'xhigh'], hot_switch: true,
            models: [
              { id: 'sonnet', label: 'Sonnet', efforts: ['low', 'medium', 'high', 'xhigh'], featured: true },
              { id: 'opus', label: 'Opus', efforts: ['low', 'medium', 'high', 'xhigh'], featured: true },
            ],
          },
        },
      }) };
    }
    if (url === '/api/switch-model') {
      return { ok: true, json: async () => ({
        ok: true, host: 'local', pane: '%3', pid: '321', agent: 'claude',
        model: 'opus', model_label: 'Opus', effort: 'xhigh', commands: ['/model opus', '/effort xhigh'],
      }) };
    }
    return { ok: true, json: async () => ({ ok: true, users: [], agent: '' }) };
  });
  const card = {
    host: 'local', pane: '%3', pid: '321', cli: 'claude', agent: 'claude',
    state: 'RUNNING', tracked: true, model: 'sonnet', model_label: 'Sonnet', effort: 'high',
    project: 'demo', path: '/proj/demo', updated: 10,
  };
  ui.render({ agents: [card], hosts: [{ name: 'local', source: 'local' }] });
  ui.open(card);
  assert.match(ui.elements.get('sheet-env').innerHTML, /data-toggle-model/);
  assert.match(ui.elements.get('sheet-env').innerHTML, /class="model">sonnet</);
  // Clicking the model chip opens the drawer and locks controls while RUNNING.
  const toggleBtn = { setAttribute() {} };
  ui.elements.get('sheet-env').listeners.click({ target: { closest: s => (s === '[data-toggle-model]' ? toggleBtn : null) } });
  await Promise.resolve(); await Promise.resolve();
  assert.equal(ui.elements.get('sheet-model').hidden, false);
  assert.equal(ui.elements.get('sheet-model-apply').disabled, true);
  assert.match(ui.elements.get('sheet-model-status').textContent, /執行中/);
  // Once IDLE, selecting opus + xhigh and applying calls /api/switch-model and updates card + sheet immediately.
  card.state = 'IDLE';
  ui.context.renderSheetModel(card);
  ui.elements.get('sheet-model-chips').listeners.click({ target: { closest: s => (s === '[data-model-pick]' ? { dataset: { modelPick: 'opus' }, disabled: false } : null) } });
  ui.elements.get('sheet-model-efforts').listeners.click({ target: { closest: s => (s === '[data-effort-pick]' ? { dataset: { effortPick: 'xhigh' }, disabled: false } : null) } });
  assert.equal(ui.elements.get('sheet-model-apply').disabled, false);
  await ui.context.applySheetModelSwitch();
  const req = JSON.parse(calls.find(([url]) => url === '/api/switch-model')[1].body);
  assert.deepEqual(req, { host: 'local', pane: '%3', pid: '321', agent: 'claude', model: 'opus', effort: 'xhigh' });
  assert.equal(card.model, 'opus');
  assert.equal(card.effort, 'xhigh');
  assert.match(ui.elements.get('sheet-model-status').textContent, /已切換.*\/model opus/);
});

test('markdown fenced code blocks wrap with language label, trim trailing newline, and copy cleanly', async () => {
  const copied = [];
  const ui = dashboard({
    globals: {
      marked: {
        setOptions() {},
        parse: text => text,
      },
      DOMPurify: { addHook() {}, sanitize: html => html },
      navigator: { clipboard: { writeText: async text => { copied.push(text); } } },
    },
  });

  const sampleHtml = '<p>1. 在終端機執行：</p>'
    + '<pre><code class="language-bash">agy mcp add --type http notion https://mcp.notion.com/mcp\n</code></pre>'
    + '<pre><code class="language-json">{\n  &quot;mcpServers&quot;: {\n    &quot;notion&quot;: { &quot;url&quot;: &quot;https://mcp.notion.com/mcp&quot; }\n  }\n}\n</code></pre>'
    + '<pre><code>plain cmd\n</code></pre>';
  const rendered = ui.context.renderMarkdown(sampleHtml);
  assert.equal((rendered.match(/class="md-code-block"/g) || []).length, 3);
  assert.equal((rendered.match(/data-code-copy/g) || []).length, 3);
  assert.match(rendered, /<span class="md-code-lang">bash<\/span>/);
  assert.match(rendered, /<span class="md-code-lang">json<\/span>/);
  assert.match(rendered, /<pre><code class="language-bash">agy mcp add --type http notion https:\/\/mcp\.notion\.com\/mcp<\/code><\/pre>/);
  assert.match(rendered, /<pre><code>plain cmd<\/code><\/pre>/);

  // Clicking the copy button inside the reader copies the exact code text and shows feedback.
  let openedReader = false;
  ui.context.openReaderFromSheet = () => { openedReader = true; };
  const timers = [];
  ui.context.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
  ui.context.clearTimeout = () => {};

  const classes = new Set();
  const makeCopyBtn = (codeText, { inReader = false } = {}) => {
    const block = { querySelector: sel => (sel === 'pre code' ? { textContent: codeText } : null) };
    const btn = {
      innerHTML: '',
      classList: {
        add: c => classes.add(c),
        remove: c => classes.delete(c),
        contains: c => classes.has(c),
      },
      closest: sel => (sel === '.md-code-block' ? block
        : sel === '[data-code-copy]' ? btn
        : (inReader && sel === '#reader-body') ? ui.elements.get('reader-body') : null),
    };
    return btn;
  };

  // Reader click path
  const readerBtn = makeCopyBtn('agy mcp add --type http notion https://mcp.notion.com/mcp', { inReader: true });
  let prevented = false;
  ui.elements.get('reader-body').listeners.click({
    target: readerBtn,
    preventDefault() { prevented = true; },
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(prevented, true);
  assert.deepEqual(copied, ['agy mcp add --type http notion https://mcp.notion.com/mcp']);
  assert.equal(classes.has('is-copied'), true);
  assert.match(readerBtn.innerHTML, /已複製/);
  assert.equal(ui.elements.get('reader-status').textContent, '已複製程式碼');
  timers.at(-1).fn();
  assert.equal(classes.has('is-copied'), false);
  assert.match(readerBtn.innerHTML, /複製/);

  // Sheet preview click path copies without triggering openReaderFromSheet.
  ui.context.readerOpen = false;
  const sheetBtn = makeCopyBtn('{\n  "mcpServers": {}\n}');
  let stopped = false;
  ui.elements.get('sheet-preview').listeners.click({
    target: {
      closest: sel => (sel === '[data-code-copy]' ? sheetBtn
        : sel === '.preview-line[data-role]' ? { dataset: { role: 'agent', index: '0' } } : null),
    },
    preventDefault() {},
    stopPropagation() { stopped = true; },
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(stopped, true);
  assert.equal(openedReader, false);
  assert.equal(copied[1], '{\n  "mcpServers": {}\n}');
  assert.equal(ui.elements.get('app-toast-text').textContent, '已複製');
});

test('window index badge is visually prominent on cards and message detail shows agent, model, effort, and target', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  assert.match(html, /\.title-line > \.loc \{[^}]*border: 1px solid[\s\S]*?background:[\s\S]*?font-weight: 700;/);
  assert.match(html, /\.title-line > \.loc::before \{[^}]*content: "#";/);
  assert.match(html, /\.sheet-env \.loc \{[^}]*border: 1px solid[\s\S]*?font-weight: 700;/);
  assert.match(html, /\.reader-meta \.loc \{[^}]*border: 1px solid[\s\S]*?font-weight: 700;/);
  assert.match(html, /\.reader-meta \.effort \{[^}]*border: 1px solid/);

  const ui = dashboard();
  const a = {
    host: 'Brian-MBP', state: 'IDLE', tracked: true, needs_review: true, reviewed: false,
    pane: '%1', pid: '9', project: 'awesome-studio', title: 'QA review',
    session: '0', window_index: 0, pane_index: 0,
    cli: 'claude', agent: 'claude',
    model: 'claude-sonnet-5-5', model_label: 'sonnet 5.5', effort: 'high',
    branch: 'main', dirty: true,
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }, { name: 'cicd-1', ok: true }], agents: [a] });
  ui.open(a);
  assert.match(ui.elements.get('sheet-env').innerHTML, /class="loc" title="tmux 0:0\.0">0:0\.0</);
  assert.match(ui.elements.get('sheet-env').innerHTML, /class="agent-name">claude</);

  ui.context.showReader(a, { role: 'agent', host: 'Brian-MBP', pane: '%1', pid: '9', index: 0 });
  const meta = ui.elements.get('reader-meta');
  assert.equal(meta.hidden, false);
  assert.match(meta.innerHTML, /class="loc" title="tmux 0:0\.0">0:0\.0</);
  assert.match(meta.innerHTML, /class="cli sm claude"/);
  assert.match(meta.innerHTML, /class="agent-name">claude</);
  assert.match(meta.innerHTML, /class="model" title="claude-sonnet-5-5">claude-sonnet-5-5</);
  assert.match(meta.innerHTML, /class="effort" title="思考強度">high</);
  assert.match(meta.innerHTML, /class="host-chip tone-\d+" title="Brian-MBP">Brian-MBP</);

  // Live poll updating model/effort refreshes the open reader header metadata too.
  ui.render({
    hosts: [{ name: 'Brian-MBP', ok: true }, { name: 'cicd-1', ok: true }],
    agents: [{ ...a, model: 'claude-opus-5-5', effort: 'max' }],
  });
  assert.match(meta.innerHTML, /class="model" title="claude-opus-5-5">claude-opus-5-5</);
  assert.match(meta.innerHTML, /class="effort" title="思考強度">max</);

  // Fallback to model_label and XSS escaping; hides when agent has no metadata fields.
  ui.context.fillReaderMeta({ cli: '<cli>', model_label: '<b>m</b>', effort: '"xhigh"' });
  assert.equal(meta.hidden, false);
  assert.doesNotMatch(meta.innerHTML, /<cli>|<b>/);
  assert.match(meta.innerHTML, /&lt;cli&gt;/);
  assert.match(meta.innerHTML, /&lt;b&gt;m&lt;\/b&gt;/);
  assert.match(meta.innerHTML, /&quot;xhigh&quot;/);

  const single = dashboard();
  single.render({ hosts: [{ name: 'only', ok: true }], agents: [] });
  single.context.fillReaderMeta({ project: 'plain' });
  const singleMeta = single.elements.get('reader-meta');
  assert.equal(singleMeta.hidden, true);
  assert.equal(singleMeta.innerHTML, '');
});

test('design scales: corner radii use the --r-* tokens and no text is set below --fs-micro', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const css = html.slice(html.indexOf('<style>'), html.indexOf('</style>'));

  // Every single-value radius is a token, a pill (999px) or a hairline bar (3px and under).
  const literal = [...css.matchAll(/border-radius:\s*([\d.]+)px\s*[;}\n]/g)]
    .map((m) => Number(m[1]))
    .filter((n) => n > 3 && n !== 999);
  assert.deepEqual(literal, [], 'use var(--r-xs|sm|md|lg|xl) for corner radii');
  assert.match(css, /--r-xs: 4px;[\s\S]*--r-sm: 6px;[\s\S]*--r-md: 8px;[\s\S]*--r-lg: 12px;[\s\S]*--r-xl: 16px;/);

  // Type floor: --fs-micro (0.68rem) is the smallest size on the page.
  const small = [...css.matchAll(/font(?:-size)?:\s*(?:[\d]+\s+)?(0?\.\d+)rem/g)]
    .map((m) => Number(m[1]))
    .filter((n) => n < 0.68);
  assert.deepEqual(small, [], 'nothing below --fs-micro');
});

test('on touch screens every sheet header button has a 44px hit box that touches no neighbour', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const start = html.indexOf('@media (pointer: coarse)');
  assert.ok(start > 0, 'coarse-pointer block exists');
  const block = html.slice(start, html.indexOf('.section {', start));

  // 36px visual buttons, 8px apart, each padded by a 4px ::before: 44px boxes that meet but never overlap.
  assert.match(block, /\.sheet-actions \{ gap: 8px; \}/);
  assert.match(block, /\.sheet-actions :is\(\.sheet-later, \.sheet-kill\) \{ height: 36px; min-width: 36px; \}/);
  assert.match(block, /\.sheet-actions :is\(\.sheet-later, \.sheet-kill, \.icon-btn\)::before \{[^}]*inset: -4px;/);
  // The header's own markup holds exactly these four controls.
  const actions = html.slice(html.indexOf('<div class="sheet-actions">'), html.indexOf('<div class="sheet-context"'));
  assert.deepEqual(
    [...actions.matchAll(/id="(sheet-[a-z]+)"/g)].map((m) => m[1]),
    ['sheet-later', 'sheet-kill', 'sheet-refresh', 'sheet-close'],
  );
});

test('card meta line shows the agent product icon, not a colour dot', () => {
  const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
  const css = html.slice(html.indexOf('<style>'), html.indexOf('</style>'));
  // The icon is the small badge's own 14px image: nothing on the card may hide it or turn it into a dot.
  assert.match(css, /\.cli\.sm img \{ width: 14px; height: 14px; \}/);
  assert.doesNotMatch(css, /\.env \.cli\.sm img \{ display: none; \}/);
  assert.doesNotMatch(css, /--cli-color/);

  const ui = dashboard();
  ui.render({
    hosts: [{ name: 'workstation', ok: true }],
    agents: [{ ...agent('workstation', 'RUNNING'), cli: 'claude', model_label: 'opus 5.5', project: 'demo' }],
  });
  const list = ui.elements.get('list').innerHTML;
  assert.match(list, /<span class="agent-id"><span class="cli sm claude" title="claude"><img src="\/icons\/claude\.svg"/);
  assert.match(list, /<span class="model">opus 5\.5<\/span>/);
});

test('custom title leads the card while moving project to meta, and tags cap at 3 with +N overflow', () => {
  const ui = dashboard();
  const customCard = {
    ...agent('mini', 'WAIT'),
    pane: '%1', pid: '101', cli: 'claude', model_label: 'opus 5.5',
    project: 'cory', title: 'Agent Auto Title',
    custom_title: '登入 401 <緊急修復>',
    tags: ['hotfix', 'PR#412', 'auth', 'p0'],
  };
  const plainCard = {
    ...agent('mini', 'RUNNING'),
    pane: '%2', pid: '102', cli: 'codex', model_label: 'gpt-6',
    project: 'fx', title: 'Normal Agent Title',
    custom_title: '', tags: ['research'],
  };
  ui.render({ hosts: [{ name: 'mini', ok: true }], agents: [customCard, plainCard] });
  const list = ui.elements.get('list').innerHTML;
  assert.match(list, /<span class="card-title custom">登入 401 &lt;緊急修復&gt;<\/span>/);
  assert.match(list, /<div class="card-meta"><div class="env"><span class="agent-id"><span class="cli sm claude"[\s\S]*?<span class="cli-name">Claude<\/span><span class="model">opus 5\.5<\/span><\/span><span class="project" title="cory">cory<\/span>/);
  assert.doesNotMatch(list, /Agent Auto Title/);
  assert.match(list, /<div class="card-tags">[\s\S]*?#hotfix[\s\S]*?#PR#412[\s\S]*?#auth[\s\S]*?\+1<\/span><\/div>/);
  assert.doesNotMatch(list, />#p0</);
  // Plain card keeps project as primary title and agent auto-title in session-context, plus its tag.
  assert.match(list, /<span class="card-title">fx<\/span>[\s\S]*?<div class="session-context">Normal Agent Title<\/div>/);
  assert.match(list, /#research<\/span>/);
});

test('sheet inline editor saves custom title and tags, commits pending tag input, and updates known suggestions', async () => {
  const requests = [];
  const ui = dashboard(async (url, options) => {
    requests.push({ url, body: options?.body ? JSON.parse(options.body) : null });
    if (url === '/api/session-meta') {
      const sent = JSON.parse(options.body);
      return response({
        ok: true, host: sent.host, pane: sent.pane, pid: sent.pid,
        session_key: 'claude:' + 'a'.repeat(24),
        custom_title: sent.custom_title, tags: sent.tags,
        known_tags: [...sent.tags, 'backend'],
      });
    }
    return response({ ok: true, preview: { users: [], agent: '' } });
  });
  const card = {
    ...agent('mini', 'IDLE'),
    pane: '%3', pid: '303', cli: 'claude', project: 'cory',
    title: 'Fix OAuth callback', custom_title: '', tags: [],
  };
  ui.render({
    hosts: [{ name: 'mini', ok: true }],
    agents: [card],
    known_tags: ['hotfix', 'backend'],
  });
  ui.open(card);
  assert.equal(ui.elements.get('sheet-title').textContent, 'cory');
  assert.equal(ui.elements.get('sheet-context').textContent, 'Fix OAuth callback');
  assert.match(ui.elements.get('sheet-tags').innerHTML, /\+ 標題／標籤/);

  // Open inline editor from sheet-tags trigger.
  ui.elements.get('sheet-tags').listeners.click({ target: { closest: sel => sel === '[data-toggle-meta]' ? {} : null } });
  assert.equal(ui.elements.get('sheet-meta-editor').hidden, false);
  assert.match(ui.elements.get('sheet-tag-suggestions').innerHTML, /\+hotfix/);
  assert.match(ui.elements.get('sheet-tag-suggestions').innerHTML, /\+backend/);

  // Use agent title helper, pick a suggestion, and type one more unsubmitted tag before saving.
  ui.elements.get('sheet-title-use-agent').listeners.click();
  assert.equal(ui.elements.get('sheet-custom-title').value, 'Fix OAuth callback');
  ui.elements.get('sheet-custom-title').value = 'OAuth 401 修復';
  ui.elements.get('sheet-custom-title').listeners.input();
  ui.elements.get('sheet-tag-suggestions').listeners.click({
    target: { closest: () => ({ dataset: { pickTag: 'hotfix' } }) },
  });
  ui.elements.get('sheet-tag-input').value = '#PR#412';
  await ui.elements.get('sheet-meta-save').listeners.click();
  await settle();

  const metaReq = requests.find(r => r.url === '/api/session-meta');
  assert.ok(metaReq, 'POST /api/session-meta sent');
  assert.deepEqual(metaReq.body, {
    host: 'mini', pane: '%3', pid: '303',
    custom_title: 'OAuth 401 修復', tags: ['hotfix', 'PR#412'],
  });
  assert.equal(ui.elements.get('sheet-meta-editor').hidden, true);
  assert.equal(ui.elements.get('sheet-title').textContent, 'OAuth 401 修復');
  assert.equal(ui.elements.get('sheet-context').textContent, 'cory · Fix OAuth callback');
  assert.match(ui.elements.get('sheet-tags').innerHTML, /#hotfix[\s\S]*?#PR#412[\s\S]*?編輯標題／標籤/);
  assert.match(ui.elements.get('list').innerHTML, /<span class="card-title custom">OAuth 401 修復<\/span>/);

  // Escape closes only the inline editor without closing the sheet.
  ui.elements.get('sheet-title').listeners.click();
  assert.equal(ui.elements.get('sheet-meta-editor').hidden, false);
  ui.document.listeners.keydown({ key: 'Escape' });
  assert.equal(ui.elements.get('sheet-meta-editor').hidden, true);
  assert.equal(ui.elements.get('sheet-root').hidden, false);
});

test('single-select tag filter scopes cards, combines with project filter, persists in sessionStorage, and exposes wait notice', () => {
  const store = {};
  const storage = {
    getItem: k => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: k => { delete store[k]; },
  };
  const ui = dashboard({ globals: { sessionStorage: storage } });
  const a1 = filterSession('claude', 'alpha', 'RUNNING', { project: 'Cory', custom_title: 'T1', tags: ['hotfix', 'PR#1'] });
  const a2 = filterSession('codex', 'alpha', 'WAIT', { project: 'Cory', custom_title: 'T2', tags: ['research'] });
  const a3 = filterSession('agy', 'beta', 'RUNNING', { project: 'Fx', custom_title: 'T3', tags: ['Hotfix'] });
  ui.render({ hosts: [{ name: 'alpha', ok: true }, { name: 'beta', ok: true }], agents: [a1, a2, a3] });

  const tagRow = ui.elements.get('tag-filters');
  assert.equal(tagRow.hidden, false);
  assert.deepEqual([...tagRow.innerHTML.matchAll(/data-tag-filter="([^"]*)"/g)].map(m => m[1]),
    ['', 'hotfix', 'pr#1', 'research']);
  assert.match(tagRow.innerHTML, /#hotfix<span class="count">2<\/span>/);

  // Select #hotfix (single-select): keeps T1 (Cory) and T3 (Fx), hides T2 (WAIT -> wait notice appears).
  tagRow.listeners.click({ target: { closest: () => ({ dataset: { tagFilter: 'hotfix' } }) } });
  assert.equal(store['tmux-attn:tag-filter'], 'hotfix');
  assert.match(ui.elements.get('list').innerHTML, /T1[\s\S]*?T3|T3[\s\S]*?T1/);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, />T2</);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'running'), 2);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'wait'), 0);
  assert.match(ui.elements.get('filter-active-chips').innerHTML, /標籤：#hotfix ×/);
  assert.match(ui.elements.get('meta').textContent, /標籤 #hotfix/);
  assert.equal(ui.elements.get('other-project-wait').hidden, false);
  assert.match(ui.elements.get('other-project-wait').textContent, /1 個等你/);

  // Combine with project filter Cory -> only T1 remains.
  pickProject(ui, 'cory');
  assert.match(ui.elements.get('list').innerHTML, />T1</);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, />T3</);
  assert.match(ui.elements.get('filter-active-chips').innerHTML, /全部清除/);

  // Clear tag chip keeps project filter.
  ui.elements.get('filter-active-chips').listeners.click({
    target: { closest: sel => sel === '[data-clear-tag]' ? {} : null },
  });
  assert.equal(store['tmux-attn:tag-filter'], undefined);
  assert.match(ui.elements.get('list').innerHTML, />T2</);
  assert.doesNotMatch(ui.elements.get('list').innerHTML, />T3</);

  // Selecting tag then clicking wait notice clears filters and jumps to wait.
  const waitSection = { style: {}, scrollIntoView() { this.scrolled = true; } };
  const origGetById = ui.document.getElementById;
  ui.document.getElementById = id => (id === 'group-wait' ? waitSection : origGetById(id));
  tagRow.listeners.click({ target: { closest: () => ({ dataset: { tagFilter: 'hotfix' } }) } });
  ui.elements.get('other-project-wait').listeners.click();
  assert.equal(store['tmux-attn:tag-filter'], undefined);
  assert.equal(waitSection.scrolled, true);
  assert.equal(statCount(ui.elements.get('summary').innerHTML, 'wait'), 1);

  // When no live cards have tags, tag filter row hides and stale stored filter clears.
  store['tmux-attn:tag-filter'] = 'gone';
  const reloaded = dashboard({ globals: { sessionStorage: storage } });
  reloaded.render({ hosts: [{ name: 'alpha', ok: true }], agents: [filterSession('claude', 'alpha', 'RUNNING', { project: 'Cory' })] });
  assert.equal(reloaded.elements.get('tag-filters').hidden, true);
  assert.equal(store['tmux-attn:tag-filter'], undefined);
});

test('sheet result header renders copy icon next to 全文 and copies full text without opening reader', async () => {
  const copied = [];
  const fullReply = '# PR #78 Review\n\nFull markdown report body.';
  const t = readerSetup({
    clipboard: { writeText: async text => { copied.push(text); } },
    message: async () => jsonReply({ ok: true, text: fullReply, chars: fullReply.length }),
  });
  await openSheetWithPreview(t);
  const previewHtml = t.el('sheet-preview').innerHTML;
  assert.match(previewHtml, /<div class="preview-actions"><button type="button" class="result-copy" data-result-copy[^>]*aria-label="複製結果"/);
  assert.match(previewHtml, /data-result-copy[\s\S]*?<button type="button" class="open-full">全文<\/button><\/div>/);

  let prevented = false;
  let stopped = false;
  const fakeButton = {
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
    },
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; },
    innerHTML: '',
  };
  t.el('sheet-preview').listeners.click({
    target: { closest: sel => (sel === '[data-result-copy]' ? fakeButton : null) },
    preventDefault() { prevented = true; },
    stopPropagation() { stopped = true; },
  });
  await t.settle();
  assert.equal(prevented, true);
  assert.equal(stopped, true);
  assert.deepEqual(copied, [fullReply]);
  assert.equal(fakeButton.classList.classes.has('is-copied'), true);
  assert.equal(fakeButton.attrs['aria-label'], '已複製結果');
  assert.equal(t.el('reader-root').hidden, true);
});

test('dynamic state phases, arrival transition highlight, and cooldown progress render cleanly', () => {
  const ui = dashboard();
  const futureSec = Math.floor(Date.now() / 1000) + 90;
  const runningThinking = {
    host: 'Brian-MBP', pane: '%1', pid: '101', agent: 'claude', tracked: true,
    state: 'RUNNING', category: 'running', phase: 'thinking', project: 'qiu',
    reason: '正在工作', activity: { title: 'Planning', summary: 'Checking diff', action: '', tools: 3, phase: 'thinking' },
  };
  const runningBg = {
    host: 'Brian-MBP', pane: '%2', pid: '102', agent: 'claude', tracked: true,
    state: 'RUNNING', category: 'running', phase: 'background', background_wait: true, project: 'wallet',
    reason: '等待背景工作（waiting on 1 shell）· 可先看進度',
  };
  const runningCooldown = {
    host: 'Brian-MBP', pane: '%3', pid: '103', agent: 'agy', tracked: true,
    state: 'RUNNING', category: 'running', phase: 'cooldown', project: 'minday',
    reason: '正在工作',
    retry: { enabled: true, phase: 'scheduled', attempts: 1, max_attempts: 5, next_at: futureSec, reason: '等待續跑', revision: 2 },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [runningThinking, runningBg, runningCooldown] });
  const list1 = ui.elements.get('list').innerHTML;
  assert.match(list1, /data-key="Brian-MBP\|%1\|101" data-phase="thinking"/);
  assert.match(list1, /思考中/);
  assert.match(list1, /data-key="Brian-MBP\|%2\|102" data-phase="background"/);
  assert.match(list1, /data-key="Brian-MBP\|%3\|103" data-phase="cooldown"/);
  assert.match(list1, /data-retry-progress="Brian-MBP\|%3\|103"/);
  assert.doesNotMatch(list1, /data-arrived="1"/);

  // Transition %1 from running -> review triggers one-shot arrival attribute.
  const finishedReview = {
    ...runningThinking,
    state: 'IDLE', category: 'review', phase: 'done', needs_review: true, unread: true,
    revision: 5, acknowledged: 1, reason: '已完成，尚未查看', activity: undefined,
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [finishedReview, runningBg, runningCooldown] });
  const list2 = ui.elements.get('list').innerHTML;
  assert.match(list2, /data-key="Brian-MBP\|%1\|101" data-phase="done" data-arrived="1"/);
});

test('desktop docked sheet stays consistent with its card after send across running, streaming preview, wait, and completion', async () => {
  const desktopWin = { matchMedia: query => ({ matches: query === '(min-width: 1200px)' }) };
  let previewPayload = {
    ok: true,
    revision: 10,
    viewable: true,
    preview: { users: ['old prompt'], agent: '兩件都完成了：新原則已推上 PR #78' },
    questions: [],
  };
  let previewCalls = 0;
  const ackRevisions = [];
  const ui = dashboard({
    window: desktopWin,
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') {
        previewCalls += 1;
        return response(previewPayload);
      }
      if (url === '/api/ack') {
        const body = JSON.parse(options.body);
        ackRevisions.push(body.revision);
        return response({ ok: true, acknowledged: body.revision });
      }
      if (url === '/api/send') return response({ ok: true });
      return response({ ok: true });
    },
  });

  const base = {
    host: 'Brian-MBP', pane: '%8', pid: '808', agent: 'claude', cli: 'claude', tracked: true,
    session: '0', window_index: 8, pane_index: 0, project: 'qiu', custom_title: '優化 QIU 2.0 - Opus',
    branch: 'feat/v2.0', dirty: true, model: 'claude-opus-5-6', model_label: 'opus 5.6',
  };
  const idleRev10 = {
    ...base, state: 'IDLE', category: 'idle', needs_review: true, reviewed: true, unread: false,
    revision: 10, acknowledged: 10, updated: 1000, age: '6m', reason: '已完成，已查看',
    preview: { users: ['old prompt'], agent: '兩件都完成了' },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [idleRev10] });
  await ui.open(idleRev10);
  await settle();
  assert.equal(previewCalls, 1);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'idle');
  assert.equal(ui.elements.get('sheet-reason').textContent, '已完成，已查看');
  assert.match(ui.elements.get('sheet-env').innerHTML, /6m/);
  assert.equal(ui.elements.get('sheet-later').hidden, false);

  // User sends a follow-up message from the docked right workspace.
  ui.elements.get('sheet-text').value = '其實這 13 題，請先讀原始課程內容';
  await ui.elements.get('sheet-form').listeners.submit({ preventDefault() {} });
  await settle();
  assert.equal(ui.elements.get('sheet-root').hidden, false, 'desktop docked panel stays open after send');
  assert.equal(ui.elements.get('sheet-status').textContent, '已貼上');

  // Stale poll before hook fires keeps 已貼上 and avoids redundant preview fetches.
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [idleRev10] });
  await settle();
  assert.equal(ui.elements.get('sheet-status').textContent, '已貼上');
  assert.equal(previewCalls, 1);

  // Hook transitions pane to RUNNING (rev 11): right panel updates status, age, later button, clears 已貼上, and reloads preview.
  previewPayload = {
    ok: true,
    revision: 11,
    viewable: false,
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '兩件都完成了：新原則已推上 PR #78' },
    questions: [],
  };
  const runningRev11Start = {
    ...base, state: 'RUNNING', category: 'running', needs_review: false, reviewed: false, unread: false,
    revision: 11, acknowledged: 10, updated: 1100, age: '0s', reason: '',
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '兩件都完成了' },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [runningRev11Start] });
  await settle();
  assert.equal(previewCalls, 2);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'running');
  assert.equal(ui.elements.get('sheet-reason').textContent, '');
  assert.match(ui.elements.get('sheet-env').innerHTML, /0s/);
  assert.doesNotMatch(ui.elements.get('sheet-env').innerHTML, /6m/);
  assert.equal(ui.elements.get('sheet-later').hidden, true);
  assert.equal(ui.elements.get('sheet-status').textContent, '');
  assert.equal(ui.elements.get('sheet-refresh-label').textContent, '重新整理內容');
  assert.match(ui.elements.get('sheet-preview').innerHTML, /其實這 13 題/);

  // While still RUNNING at the SAME revision 11 and SAME updated timestamp, transcript streams an intermediate assistant reply.
  previewPayload = {
    ok: true,
    revision: 11,
    viewable: false,
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '可以，我來試。我會先讀課程原始內容。' },
    questions: [],
  };
  const runningRev11Streaming = {
    ...runningRev11Start,
    age: '1m',
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '可以，我來試。我會先讀課程原始內容。' },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [runningRev11Streaming] });
  await settle();
  assert.equal(previewCalls, 3);
  assert.match(ui.elements.get('sheet-env').innerHTML, /1m/);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /可以，我來試/);
  assert.equal(ui.elements.get('sheet-refresh-label').textContent, '重新整理內容');

  // Re-rendering the exact same snapshot does not trigger duplicate /api/preview requests.
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [runningRev11Streaming] });
  await settle();
  assert.equal(previewCalls, 3);

  // Agent pauses to ask a question (WAIT, rev 12): header and interactive questions update live.
  previewPayload = {
    ok: true,
    revision: 12,
    viewable: false,
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '要不要一併檢查安全案例？' },
    questions: [{ id: 'q1', group: 'g1', header: '範圍', title: '要包含安全案例嗎？', options: [{ label: '要' }, { label: '先不用' }], multi: false, free_text: false }],
  };
  const waitRev12 = {
    ...base, state: 'WAIT', category: 'wait', needs_review: false, reviewed: false, unread: true,
    revision: 12, acknowledged: 10, updated: 1200, age: '0s', reason: 'Answer or decision needed',
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '要不要一併檢查安全案例？' },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [waitRev12] });
  await settle();
  assert.equal(previewCalls, 4);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'wait');
  assert.equal(ui.elements.get('sheet-reason').textContent, 'Answer or decision needed');
  assert.equal(ui.elements.get('sheet-ask').hidden, false);
  assert.match(ui.elements.get('sheet-ask').innerHTML, /要包含安全案例嗎/);

  // Turn completes (IDLE, needs_review, rev 13): live-follow loads the final reply and acknowledges it visibly.
  previewPayload = {
    ok: true,
    revision: 13,
    viewable: true,
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '13 題依據全部整理完成。' },
    questions: [],
  };
  const reviewRev13 = {
    ...base, state: 'IDLE', category: 'review', needs_review: true, reviewed: false, unread: true,
    revision: 13, acknowledged: 10, updated: 1300, age: '0s', reason: '已完成，尚未查看',
    preview: { users: ['其實這 13 題，請先讀原始課程內容'], agent: '13 題依據全部整理完成。' },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [reviewRev13] });
  await settle();
  assert.equal(previewCalls, 5);
  assert.deepEqual(ackRevisions, [13]);
  assert.equal(ui.elements.get('sheet-ask').hidden, true);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /13 題依據全部整理完成/);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'idle');
  assert.equal(ui.elements.get('sheet-reason').textContent, '已完成，已查看');
  assert.equal(ui.elements.get('sheet-later').hidden, false);

  // Once the followed turn settles, a later unrelated background review (rev 14) preserves reading stability.
  previewPayload = {
    ok: true,
    revision: 14,
    viewable: true,
    preview: { users: ['external'], agent: 'unrelated newer result' },
    questions: [],
  };
  const reviewRev14 = {
    ...reviewRev13, revision: 14, acknowledged: 13, updated: 1400, reason: '背景新回合已完成',
    preview: { users: ['external'], agent: 'unrelated newer result' },
  };
  ui.render({ hosts: [{ name: 'Brian-MBP', ok: true }], agents: [reviewRev14] });
  await settle();
  assert.equal(previewCalls, 5, 'unrelated background review does not replace viewed result');
  assert.deepEqual(ackRevisions, [13], 'unrelated background review is not auto-acknowledged');
  assert.match(ui.elements.get('sheet-preview').innerHTML, /13 題依據全部整理完成/);
  assert.equal(ui.elements.get('sheet-refresh-label').textContent, '有新訊息');
});

test('open sheet keeps env metadata and model drawer locks in sync on polls and external tmux runs', async () => {
  let previewCalls = 0;
  let previewPayload = { ok: true, revision: 5, viewable: true, preview: { users: ['hi'], agent: 'done 5' }, questions: [] };
  const ui = dashboard(async url => {
    if (url === '/api/preview') { previewCalls += 1; return response(previewPayload); }
    if (url === '/api/ack') return response({ ok: true, acknowledged: 5 });
    if (url === '/api/models') return response({ ok: true, models: [{ id: 'sonnet', label: 'Sonnet', efforts: ['high'] }] });
    return response({ ok: true });
  });
  const idleRev5 = {
    host: 'lab', pane: '%5', pid: '505', agent: 'claude', cli: 'claude', tracked: true,
    state: 'IDLE', category: 'idle', needs_review: true, reviewed: true, unread: false,
    revision: 5, acknowledged: 5, updated: 500, age: '6m', branch: 'main', dirty: false,
    model: 'sonnet', model_label: 'sonnet', reason: '已完成，已查看',
    preview: { users: ['hi'], agent: 'done 5' },
  };
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [idleRev5] });
  await ui.open(idleRev5);
  await settle();
  // Open model drawer while IDLE (unlocked).
  const toggleBtn = { setAttribute() {} };
  ui.elements.get('sheet-env').listeners.click({ target: { closest: s => (s === '[data-toggle-model]' ? toggleBtn : null) } });
  await settle();
  assert.equal(ui.elements.get('sheet-model').hidden, false);
  assert.equal(ui.elements.get('sheet-model-input').disabled, false);

  // Same revision poll with updated age/branch/dirty refreshes env without re-fetching preview.
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [{ ...idleRev5, age: '8m', branch: 'feat/sync', dirty: true }] });
  await settle();
  assert.equal(previewCalls, 1);
  assert.match(ui.elements.get('sheet-env').innerHTML, /8m/);
  assert.match(ui.elements.get('sheet-env').innerHTML, /feat\/sync/);
  assert.match(ui.elements.get('sheet-env').innerHTML, /dirty/);

  // External tmux run transitions IDLE -> RUNNING: right panel syncs state, locks model drawer, hides later, and reloads preview.
  previewPayload = { ok: true, revision: 6, viewable: false, preview: { users: ['tmux prompt'], agent: 'working now' }, questions: [] };
  ui.render({
    hosts: [{ name: 'lab', ok: true }],
    agents: [{
      ...idleRev5, state: 'RUNNING', category: 'running', needs_review: false, reviewed: false,
      revision: 6, updated: 600, age: '0s', reason: '', preview: { users: ['tmux prompt'], agent: 'working now' },
    }],
  });
  await settle();
  assert.equal(previewCalls, 2);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'running');
  assert.equal(ui.elements.get('sheet-reason').textContent, '');
  assert.equal(ui.elements.get('sheet-later').hidden, true);
  assert.equal(ui.elements.get('sheet-model-input').disabled, true);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /working now/);
});

test('followed completion while tab is hidden defers preview acknowledgement until the tab becomes visible', async () => {
  const desktopWin = { matchMedia: query => ({ matches: query === '(min-width: 1200px)' }) };
  let previewPayload = { ok: true, revision: 10, viewable: true, preview: { users: ['a'], agent: 'old' }, questions: [] };
  const acks = [];
  const ui = dashboard({
    window: desktopWin,
    fetchRequest: async (url, options) => {
      if (url === '/api/preview') return response(previewPayload);
      if (url === '/api/ack') {
        const body = JSON.parse(options.body);
        acks.push(body.revision);
        return response({ ok: true, acknowledged: body.revision });
      }
      return response({ ok: true });
    },
  });
  const idle10 = {
    host: 'lab', pane: '%9', pid: '909', agent: 'claude', cli: 'claude', tracked: true,
    state: 'IDLE', category: 'idle', needs_review: true, reviewed: true, unread: false,
    revision: 10, acknowledged: 10, updated: 100, age: '2m', reason: '已完成，已查看',
    preview: { users: ['a'], agent: 'old' },
  };
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [idle10] });
  await ui.open(idle10);
  await settle();

  // Send message, then hide the tab before the agent finishes.
  ui.elements.get('sheet-text').value = 'finish this';
  await ui.elements.get('sheet-form').listeners.submit({ preventDefault() {} });
  await settle();
  ui.visibility('hidden');

  previewPayload = { ok: true, revision: 11, viewable: true, preview: { users: ['finish this'], agent: 'final hidden result' }, questions: [] };
  const review11 = {
    ...idle10, state: 'IDLE', category: 'review', needs_review: true, reviewed: false, unread: true,
    revision: 11, acknowledged: 10, updated: 200, age: '0s', reason: '已完成，尚未查看',
    preview: { users: ['finish this'], agent: 'final hidden result' },
  };
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [review11] });
  await settle();
  assert.deepEqual(acks, [], 'must not acknowledge while hidden');
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'review');
  assert.equal(ui.elements.get('sheet-reason').textContent, '已完成，尚未查看');
  assert.equal(ui.elements.get('sheet-refresh-label').textContent, '有新訊息');

  // Returning to the tab loads the followed result visibly and acknowledges it.
  ui.visibility('visible');
  ui.document.listeners.visibilitychange();
  await settle();
  assert.deepEqual(acks, [11]);
  assert.match(ui.elements.get('sheet-preview').innerHTML, /final hidden result/);
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'idle');
  assert.equal(ui.elements.get('sheet-reason').textContent, '已完成，已查看');
});

test('desktop quick reply and answer keep the docked sheet open and follow live updates', async () => {
  const desktopWin = { matchMedia: query => ({ matches: query === '(min-width: 1200px)' }) };
  let previewPayload = {
    ok: true, revision: 1, viewable: false,
    preview: { users: ['q'], agent: 'choose one' },
    questions: [{ id: 'q1', group: 'g1', title: 'Pick?', options: [{ label: 'Yes' }], multi: false, free_text: false }],
  };
  const ui = dashboard({
    window: desktopWin,
    allowQuickRepliesFetch: true,
    fetchRequest: async url => {
      if (url === '/api/preview') return response(previewPayload);
      if (url === '/api/quick-replies') {
        return response({ ok: true, pinned: [{ id: 'qr-1', text: '繼續', label: '繼續', auto_send: true, agent: '' }], learned: [] });
      }
      return response({ ok: true });
    },
  });
  const wait1 = {
    host: 'lab', pane: '%3', pid: '303', agent: 'claude', cli: 'claude', tracked: true,
    state: 'WAIT', category: 'wait', revision: 1, acknowledged: 0, updated: 100, age: '1m',
    reason: 'Answer or decision needed', preview: { users: ['q'], agent: 'choose one' },
  };
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [wait1] });
  await ui.open(wait1);
  await settle();

  // Answer the last question on desktop: sheet stays open with status, then clears status & updates on RUNNING.
  ui.elements.get('sheet-ask').listeners.click({
    target: { closest: s => (s === '.ask-option' ? { dataset: { qid: 'q1', option: '0' } } : null) },
  });
  ui.elements.get('sheet-ask').listeners.click({
    target: { closest: s => (s === '.ask-submit' ? { dataset: { group: 'g1' } } : null) },
  });
  await settle();
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  assert.equal(ui.elements.get('sheet-status').textContent, '已送出回答');

  previewPayload = { ok: true, revision: 2, viewable: false, preview: { users: ['Yes'], agent: 'running after answer' }, questions: [] };
  const running2 = { ...wait1, state: 'RUNNING', category: 'running', revision: 2, updated: 200, age: '0s', reason: '', preview: { users: ['Yes'], agent: 'running after answer' } };
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [running2] });
  await settle();
  assert.equal(ui.elements.get('sheet-title').dataset.state, 'running');
  assert.equal(ui.elements.get('sheet-status').textContent, '');
  assert.match(ui.elements.get('sheet-preview').innerHTML, /running after answer/);

  // Auto-send quick reply on desktop also keeps the docked sheet open and follows.
  ui.elements.get('sheet-qr-strip').listeners.click({
    target: { closest: s => (s === '[data-qr-pinned]' ? { dataset: { qrPinned: 'qr-1' } } : null) },
  });
  await settle();
  assert.equal(ui.elements.get('sheet-root').hidden, false);
  assert.equal(ui.elements.get('sheet-status').textContent, '已送出：繼續');

  previewPayload = { ok: true, revision: 3, viewable: false, preview: { users: ['繼續'], agent: 'continuing now' }, questions: [] };
  ui.render({ hosts: [{ name: 'lab', ok: true }], agents: [{ ...running2, revision: 3, updated: 300, preview: { users: ['繼續'], agent: 'continuing now' } }] });
  await settle();
  assert.equal(ui.elements.get('sheet-status').textContent, '');
  assert.match(ui.elements.get('sheet-preview').innerHTML, /continuing now/);
});

test('card meta row always leads with a distinct agent badge before project, repo, and host', () => {
  const ui = dashboard();
  const hosts = [{ name: 'Brian-MBP', ok: true }, { name: 'cicd-1', ok: true }];
  const customAgy = {
    ...agent('Brian-MBP', 'IDLE'),
    pane: '%5', pid: '501', cli: 'agy', model_label: 'Gemini 4 Neon',
    project: 'qiu', repo: 'qiu', custom_title: '優化 QIU 2.0', window_index: 5, pane_index: 0,
  };
  const customWithRepo = {
    ...agent('Brian-MBP', 'RUNNING'),
    pane: '%7', pid: '502', cli: 'claude', model_label: 'opus 5.6',
    project: 'wallet', repo: 'llm-wallet-gateway', custom_title: '效能調校', window_index: 7, pane_index: 0,
  };
  const plainCodex = {
    ...agent('Brian-MBP', 'RUNNING'),
    pane: '%0', pid: '503', cli: 'codex', model_label: 'gpt-6.2-sol',
    project: 'minday', repo: 'web-app-minday', title: '優化排版並部署至 main', window_index: 0, pane_index: 0,
  };
  const plainClaude = {
    ...agent('Brian-MBP', 'RUNNING'),
    pane: '%6', pid: '504', cli: 'claude', model_label: '',
    project: 'wallet', repo: 'llm-wallet-gateway', title: 'Rust 遷移效能與資源佔用', window_index: 6, pane_index: 0,
  };
  const repeatingModel = {
    ...agent('Brian-MBP', 'RUNNING'),
    pane: '%9', pid: '505', cli: 'grok', model_label: 'Grok 4',
    project: 'demo', repo: 'demo', window_index: 9, pane_index: 0,
  };
  ui.render({ hosts, agents: [customAgy, customWithRepo, plainCodex, plainClaude, repeatingModel] });
  const list = ui.elements.get('list').innerHTML;

  // Every card's .env starts with .agent-id, followed by project (if custom), repo (if distinct), then host.
  const envs = [...list.matchAll(/<div class="env">([\s\S]*?)<\/div>/g)].map(m => m[1]);
  assert.equal(envs.length, 5);
  for (const env of envs) {
    assert.match(env, /^<span class="agent-id">/, 'every card leads .env with .agent-id');
  }
  assert.match(
    list,
    /<div class="env"><span class="agent-id"><span class="cli sm agy"[\s\S]*?<span class="cli-name">Antigravity<\/span><span class="model">Gemini 4 Neon<\/span><\/span><span class="project" title="qiu">qiu<\/span><span class="host-chip/,
  );
  assert.match(
    list,
    /<div class="env"><span class="agent-id"><span class="cli sm claude"[\s\S]*?<span class="cli-name">Claude<\/span><span class="model">opus 5\.6<\/span><\/span><span class="project" title="wallet">wallet<\/span><span class="repo" title="llm-wallet-gateway">llm-wallet-gateway<\/span><span class="host-chip/,
  );
  assert.match(
    list,
    /<div class="env"><span class="agent-id"><span class="cli sm codex"[\s\S]*?<span class="cli-name">Codex<\/span><span class="model">gpt-6\.2-sol<\/span><\/span><span class="repo" title="web-app-minday">web-app-minday<\/span><span class="host-chip/,
  );
  assert.match(
    list,
    /<div class="env"><span class="agent-id"><span class="cli sm claude"[\s\S]*?<span class="cli-name">Claude<\/span><\/span><span class="repo" title="llm-wallet-gateway">llm-wallet-gateway<\/span><span class="host-chip/,
  );
  // Model label starting with CLI label does not duplicate the name.
  assert.match(
    list,
    /<span class="agent-id"><span class="cli sm grok"[\s\S]*?<\/span><span class="model">Grok 4<\/span><\/span>/,
  );
});
