const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '..');

test('snapshot inventory detects missing servers and truncated client lists', () => {
    const { inventoryMatches } = require('../static/dashboard_live.js');
    const inventory = [[1, 7, 2], [2, 8, 0]];
    const complete = [{server_id:1,id:7,clients:[{},{}]}, {server_id:2,id:8,clients:[]}];
    assert.equal(inventoryMatches(complete, inventory), true);
    assert.equal(inventoryMatches(complete.slice(0,1), inventory), false);
    assert.equal(inventoryMatches([{server_id:1,id:7,clients:[{}]},complete[1]], inventory), false);
    assert.equal(inventoryMatches(complete, undefined), true);
});

function fixture(sseEnabled = true, role = 'superadmin') {
    const timers = new Map();
    const events = {};
    let sequence = 0;
    let reconciles = 0;
    let hidden = false;
    class Source {
        static instances = [];
        constructor(url) { this.url = url; this.listeners = {}; Source.instances.push(this); }
        addEventListener(name, callback) { this.listeners[name] = callback; }
        emit(name, payload = {}) { this.listeners[name]?.({ data: JSON.stringify(payload) }); }
        close() { this.closed = true; }
    }
    const sandbox = {
        console, URL, URLSearchParams, AbortController, EventSource: Source,
        setTimeout: (callback, ms) => { const id = ++sequence; timers.set(id, { callback, ms }); return id; },
        clearTimeout: id => timers.delete(id), setInterval: () => 0,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        // The values base.html's boot script writes, read at module scope by the
        // extracted dashboard bundle.
        EVE_DASHBOARD: { IS_SUPERADMIN: false, USER_ROLE: role, ALLOW_FREE: true,
            BASE_COST_DAY: 0, BASE_COST_GB: 0, BASE_COST_DAY_UNLIMITED: 0,
            SSE_ENABLED: false, DASHBOARD_CACHE_SCOPE: 'scope',
            DASHBOARD_VIEW_IS_SNAPSHOT: false, PANEL_LANG: 'en' },
        document: { hidden: false, documentElement: { lang: 'en' },
            addEventListener: (name, callback) => { events[name] = callback; },
            querySelector: () => null, querySelectorAll: () => [],
            body: {},
            getElementById: id => id === 'refresh-interval' ? { value: '10' } : null },
        addEventListener: (name, callback) => { events[name] = callback; },
        localStorage: { getItem: () => null, setItem: () => {} },
        location: { origin: 'https://eve.test' },
        navigator: {},
        // base.html's panel-language helper: English text is returned unchanged.
        _t: (text, vars) => (vars ? text.replace(/\{(\w+)\}/g, (m, k) => (vars[k] == null ? m : vars[k])) : text),
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(path.join(root, 'static/dashboard_live.js'), 'utf8'), sandbox);
    vm.runInContext(fs.readFileSync(path.join(root, 'static/dashboard_boot_cache.js'), 'utf8'), sandbox);
    const live = new sandbox.DashboardLiveSync({ sseEnabled, hidden: () => hidden,
        interval: () => 10000, watched: () => [4, 5], status: () => {},
        reconcile: () => { reconciles++; } });
    const template = fs.readFileSync(path.join(root, 'templates/dashboard.html'), 'utf8');
    const scripts = [...template.matchAll(/<script nonce="\{\{ csp_nonce \}\}">([\s\S]*?)<\/script>/g)];
    // The dashboard's main script was extracted out of the template into a cacheable
    // bundle. Reading only the template's inline blocks found nothing to evaluate, so
    // every test in this file errored on `undefined[1]` while the real code drifted
    // untested.
    const inline = scripts.find(match => match[1].includes('function applySnapshotDelta'));
    const main = inline ? inline[1]
        : fs.readFileSync(path.join(root, 'static/dashboard.js'), 'utf8');
    vm.runInContext(main.replace(/\{\{[\s\S]*?\}\}/g, 'false').replace(/\{%[\s\S]*?%\}/g, '') + `
        applyFilters = () => { globalThis.renderCount = (globalThis.renderCount || 0) + 1; };
        updateStats = () => {};
        hideLoading = () => {};
        handleRefreshError = () => {};
        globalThis.dashboard = { applySnapshotFull, applySnapshotDelta, applyClientMutation,
            refreshData, paintFromBootCache, cacheSaver: dashboardCacheSaver, _captureServersSync, _serverSyncInfo, live: dashboardLive,
            data: () => allInboundsData, filtered: () => inboundsData,
            selection: bulkSelectedClientKeys, expanded: expandedInboundKeys,
            setSseTime: value => { serversSyncCapturedAt = value; } };
    `, sandbox);
    return { live, sandbox, dashboard: sandbox.dashboard, Source, timers, events, template,
        source: main, hidden: value => { hidden = value; }, reconciles: () => reconciles };
}
const inbound = (server_id, id, remark = 'inbound', clients = []) => ({ server_id, id, remark,
    protocol: 'vless', enable: true, clients });
const payload = (revision, inbounds, mode = 'full', removed = []) => ({ success: true,
    sync: { revision, mode, since: revision - 1 }, inbounds, removed, servers: [], stats: {} });
const flush = async () => { await Promise.resolve(); await Promise.resolve(); };

test('native SMS composer receives plain account text and keeps Persian and the link', () => {
    const { sandbox, source } = fixture();
    const phone = {number: '989121234567'};
    const body = '🔰 Example\n👩🏽‍💻 بازنشانی می‌شود\n🔗 https://eve.test/s/9/example';
    const shared = fs.readFileSync(path.join(root, 'static/account-message.js'), 'utf8');
    const sharedSms = shared.match(/    function buildSms\(phone, message\) \{[\s\S]*?\n    \}/)[0];
    const dashboardSms = source.match(/        function buildSmsAccountLink\(phone, message\) \{[\s\S]*?\n        \}/)[0];
    vm.runInContext(sharedSms + dashboardSms, sandbox);
    for (const build of [sandbox.buildSms, sandbox.buildSmsAccountLink]) {
        const href = build(phone, body);
        assert.equal(href.split('?')[0], 'sms:+989121234567');
        assert.equal(new URL(href).searchParams.get('body'),
            'Example\n بازنشانی می‌شود\n https://eve.test/s/9/example');
    }
});

test('No Phone intersects server and expiry filters and accepts phones in either source', () => {
    const f = fixture();
    const phone = { checked: true };
    const originalGet = f.sandbox.document.getElementById;
    f.sandbox.document.getElementById = id => id === 'no-phone-filter' ? phone : originalGet(id);
    const client = (email, comment = '', expiryType = 'expired') => ({email, comment, expiryType});
    const missing = client('alice', 'call later');
    const invalid = client('bob', '12345');
    const inputs = [inbound(1, 1, 'one', [missing, invalid,
        client('email_09121234567'), client('comment', '+49 176 12345678'),
        client('persian', '۰۹۱۲۱۲۳۴۵۶۷'), client('not-expired', '', 'unlimited')]),
        inbound(2, 2, 'two', [client('another')])];
    assert.equal(f.sandbox.filterInbounds(inputs).flatMap(i => i.clients).length, 4);
    vm.runInContext("selectedServerIds.add(1); selectedExpiryFilters.add('expired');", f.sandbox);
    const result = f.sandbox.filterInbounds(inputs);
    assert.equal(result.length, 1);
    assert.deepEqual(Array.from(result[0].clients, c => c.email), ['alice', 'bob']);
    assert.equal(inputs[0].clients.length, 6, 'the source snapshot is not mutated');
    const controls = {
        'no-phone-filter': phone,
        'global-search-input': {value:'client'},
        'search-results': {style:{}},
        'search-results-text': {},
        'clear-search-btn': {classList:{remove:()=>{}}},
        'search-select-all-btn': {style:{}},
    };
    f.sandbox.document.getElementById = id => controls[id] || originalGet(id);
    let searchRows;
    f.sandbox.updateInboundsFiltered = rows => { searchRows = rows; };
    f.sandbox.applyDisabledVisibility = () => {};
    const results = inputs.flatMap(i => i.clients.map(c => ({server_id:i.server_id,client:c})));
    f.sandbox.displaySearchResults(results, 'client');
    assert.deepEqual(Array.from(searchRows, r => r.client.email), ['alice','bob']);
    phone.checked = false;
    assert.equal(f.sandbox.filterInbounds(inputs)[0].clients.length, 5);
});

test('dashboard defaults to live sync and starts cache-only synchronization', () => {
    const f = fixture();
    assert.match(f.template, /id="auto-refresh-toggle" checked/);
    // The call site lives in the extracted bundle, not in the template's markup.
    assert.match(f.source, /refreshData\(true, \{ mode: 'cache', poll: false \}\)\.finally/);
    f.live.start();
    assert.equal(f.Source.instances.length, 1);
    assert.equal(f.timers.get(f.live.timer).ms, 10000);
});
test('SSE hello and snapshot events reconcile without acknowledging their revision', () => {
    const f = fixture(); f.live.lastAppliedRevision = 10; f.live.start();
    const source = f.Source.instances[0];
    source.emit('hello', { revision: 11 });
    source.emit('snapshot.changed', { revision: 12, server_ids: [4] });
    assert.equal(f.live.lastAppliedRevision, 10);
    assert.equal(f.live.pendingTargetRevision, 12);
    assert.equal(f.reconciles(), 2);
    assert.equal(f.live.sseStatus, 'connected');
});
test('disabled SSE and unsupported EventSource use lightweight polling', () => {
    const f = fixture(false); f.live.start();
    assert.equal(f.Source.instances.length, 0);
    assert.equal(f.live.pollingFallback, true);
    const g = fixture(); g.sandbox.EventSource = undefined; g.live.start();
    assert.equal(g.live.pollingFallback, true);
});
test('SSE error/capacity rejection closes source and polls with jittered bounded reconnect', () => {
    const f = fixture(); f.live.start(); f.Source.instances[0].onerror();
    assert.equal(f.Source.instances[0].closed, true);
    assert.equal(f.live.pollingFallback, true);
    assert.equal(f.reconciles(), 1);
    assert.ok(f.timers.get(f.live.reconnectTimer).ms >= 750);
    assert.ok(f.timers.get(f.live.reconnectTimer).ms <= 1250);
});
test('SSE reconnect resumes from applied revision and never duplicates connections', () => {
    const f = fixture(); f.live.lastAppliedRevision = 9; f.live.start(); f.live.connect();
    assert.equal(f.Source.instances.length, 1);
    f.Source.instances[0].onerror(); f.timers.get(f.live.reconnectTimer).callback();
    assert.match(f.Source.instances[1].url, /since=9/);
    f.Source.instances[1].emit('hello', { revision: 11 });
    assert.equal(f.live.pollingFallback, false);
});
test('stream bye falls back immediately and explicit pause stops both paths', () => {
    const f = fixture(); f.live.start(); f.Source.instances[0].emit('bye');
    assert.equal(f.live.pollingFallback, true);
    f.live.pause(); const calls = f.reconciles(); f.live.resumeVisible();
    assert.equal(f.reconciles(), calls);
    assert.equal(f.timers.has(f.live.timer), false);
    assert.equal(f.timers.has(f.live.reconnectTimer), false);
});
test('hidden tabs poll less often and visible/network recovery immediately reconcile', () => {
    const f = fixture(false); f.hidden(true); f.live.start();
    assert.equal(f.timers.get(f.live.timer).ms, 45000);
    f.hidden(false); f.live.resumeVisible();
    assert.equal(f.reconciles(), 1); assert.equal(f.timers.get(f.live.timer).ms, 10000);
    assert.ok(f.events.visibilitychange); assert.ok(f.events.online);
});
test('overlapping SSE/poll signals coalesce into one active request and one trailing read', async () => {
    const f = fixture(); let resolve; let runs = 0;
    const first = f.live.request(() => { runs++; return new Promise(r => { resolve = r; }); });
    await flush(); f.live.request(() => { runs++; }); f.live.request(() => { runs++; });
    assert.equal(runs, 1); resolve(); await first;
    assert.equal(f.reconciles(), 1);
});
test('aborted request cannot advance cursor or clear its successor', async () => {
    const f = fixture(); let finish; let firstRequest; let successor;
    const first = f.live.request(request => { firstRequest = request; return new Promise(r => { finish = r; }); });
    await flush();
    const second = f.live.request(request => { successor = request; return new Promise(() => {}); }, { supersede: true });
    await flush(); finish(); await first;
    assert.equal(f.live.isCurrent(firstRequest, 20), false);
    assert.equal(f.live.active, successor); assert.equal(f.live.lastAppliedRevision, null);
    void second;
});
test('older response cannot overwrite a newer applied snapshot', async () => {
    const f = fixture(); f.dashboard.live.lastAppliedRevision = 12;
    f.sandbox.fetch = async () => ({ json: async () => payload(11, [inbound(4, 1, 'old')]) });
    await f.dashboard.refreshData(true, { mode: 'cache', poll: false });
    assert.equal(f.dashboard.data().length, 0); assert.equal(f.dashboard.live.lastAppliedRevision, 12);
});
test('partial client event and mutation never acknowledge unrelated full revision', () => {
    const f = fixture(); f.live.lastAppliedRevision = 5; f.live.start();
    f.Source.instances[0].emit('client.changed', { server_id: 4, revision: 10, client_state: {} });
    assert.equal(f.live.lastAppliedRevision, 5);
    f.dashboard.live.lastAppliedRevision = 5;
    f.dashboard.applyClientMutation({ mutation: { snapshot_revision: 10 } });
    assert.equal(f.dashboard.live.lastAppliedRevision, 5);
    assert.equal(f.dashboard.live.pendingTargetRevision, 10);
});
test('missing delta base recovers with a full cache response without panel enqueue', async () => {
    const f = fixture(); const urls = []; f.dashboard.live.lastAppliedRevision = 5;
    f.sandbox.fetch = async url => { urls.push(url); return { json: async () => urls.length === 1 ?
        { ...payload(7, [], 'delta'), sync: { revision: 7, mode: 'delta', since: 6 } } : payload(7, [inbound(4, 1)]) }; };
    await f.dashboard.refreshData(true, { mode: 'cache', poll: false });
    assert.equal(urls.length, 2); assert.match(urls[0], /since=5/);
    assert.doesNotMatch(urls[1], /since=|enqueue=|force=/); assert.match(urls[1], /poll=false/);
    assert.equal(f.dashboard.live.lastAppliedRevision, 7);
});
test('unchanged poll updates freshness without rendering cards', async () => {
    const f = fixture(); f.dashboard.live.lastAppliedRevision = 7;
    f.sandbox.fetch = async () => ({ json: async () => payload(7, [], 'unchanged') });
    await f.dashboard.refreshData(true, { mode: 'cache', poll: false });
    assert.equal(f.sandbox.renderCount || 0, 0); assert.ok(f.dashboard.live.lastDashboardRefreshAt);
});
test('failed and aborted HTTP requests retain applied cursor', async () => {
    const f = fixture(); f.dashboard.live.lastAppliedRevision = 7;
    f.sandbox.fetch = async () => { throw Object.assign(new Error(), { name: 'AbortError' }); };
    await f.dashboard.refreshData(true, { mode: 'cache', poll: false });
    assert.equal(f.dashboard.live.lastAppliedRevision, 7);
    f.sandbox.fetch = async () => ({ json: async () => ({ success: false }) });
    await f.dashboard.refreshData(true, { mode: 'cache', poll: false });
    assert.equal(f.dashboard.live.lastAppliedRevision, 7); assert.ok(f.dashboard.live.lastFetchError);
});
test('rename, addition, removal and renewal merge without duplicating inbounds', () => {
    const f = fixture(); const eco5 = inbound(5, 1, 'ECO5');
    f.dashboard.applySnapshotFull(payload(1, [inbound(4, 1, 'old'), eco5]));
    f.dashboard.applySnapshotDelta(payload(2, [inbound(4, 1, 'renamed', [{ email: 'a', expiryTimestamp: 999, totalGB: 2048 }]), inbound(4, 2, 'new')], 'delta'));
    assert.equal(f.dashboard.data()[0].remark, 'renamed'); assert.equal(f.dashboard.data()[1], eco5);
    assert.equal(f.dashboard.data().length, 3);
    assert.equal(f.dashboard.data()[0].clients[0].expiryTimestamp, 999);
    assert.equal(f.dashboard.data()[0].clients[0].totalGB, 2048);
    f.dashboard.applySnapshotDelta(payload(3, [inbound(4, 2, 'new')], 'delta', [[4, 1]]));
    assert.equal(f.dashboard.data().length, 2); assert.equal(f.dashboard.filtered(), f.dashboard.data());
});
test('client moved to another inbound removes its old assignment', () => {
    const f = fixture(); f.dashboard.applySnapshotFull(payload(1, [inbound(4, 1, '', [{ email: 'a' }]), inbound(4, 2)]));
    f.dashboard.applySnapshotDelta(payload(2, [inbound(4, 1), inbound(4, 2, '', [{ email: 'a' }])], 'delta'));
    assert.equal(f.dashboard.data()[0].clients.length, 0); assert.equal(f.dashboard.data()[1].clients.length, 1);
});
test('selection survives when valid, removed clients are pruned, expansion keys survive', () => {
    const f = fixture(); f.dashboard.applySnapshotFull(payload(1, [inbound(4, 1, '', [{ email: 'a' }, { email: 'b' }])]));
    f.dashboard.selection.set('4:1:a', {}); f.dashboard.selection.set('4:1:b', {}); f.dashboard.expanded.add('v3s:4');
    f.dashboard.applySnapshotDelta(payload(2, [inbound(4, 1, '', [{ email: 'a' }])], 'delta'));
    assert.equal(f.dashboard.selection.has('4:1:a'), true); assert.equal(f.dashboard.selection.has('4:1:b'), false);
    assert.equal(f.dashboard.expanded.has('v3s:4'), true);
});
test('freshness classification ages without a new response', () => {
    const f = fixture(); f.dashboard._captureServersSync({ servers_sync: { 4: {
        sync_health: 'live', last_success_age_seconds: 3, live_max_age_seconds: 6, fresh_max_age_seconds: 60 } } });
    f.dashboard.setSseTime(Date.now() - 65000);
    assert.match(f.dashboard._serverSyncInfo(4).cls, /field-note-warn/);
});

// Minimal DOM nodes exercise the production reconciler without browser/network dependencies.
class Element {
    constructor(tag, key = '', text = '') {
        this.nodeType = 1; this.nodeName = this.tagName = tag; this.dataset = { dashboardKey: key };
        this.id = ''; this.childNodes = []; this.attrs = new Map(); this.text = text;
        this.checked = false; this.scrollTop = 0;
    }
    get attributes() { return [...this.attrs].map(([name, value]) => ({ name, value })); }
    get firstChild() { return this.childNodes[0] || null; }
    get nextSibling() { if (!this.parentNode) return null; const a = this.parentNode.childNodes; return a[a.indexOf(this) + 1] || null; }
    hasAttribute(name) { return this.attrs.has(name); }
    getAttribute(name) { return this.attrs.get(name) ?? null; }
    setAttribute(name, value) { this.attrs.set(name, value); }
    removeAttribute(name) { this.attrs.delete(name); }
    querySelector() { return null; }
    append(node) { this.insertBefore(node, null); return this; }
    insertBefore(node, before) {
        node.remove(); const index = before ? this.childNodes.indexOf(before) : this.childNodes.length;
        assert.ok(index >= 0); this.childNodes.splice(index, 0, node); node.parentNode = this;
    }
    remove() { if (this.parentNode) { const a = this.parentNode.childNodes; a.splice(a.indexOf(this), 1); this.parentNode = null; } }
    replaceWith(node) { const parent = this.parentNode; parent.insertBefore(node, this); this.remove(); }
}
class Text {
    constructor(value) { this.nodeType = 3; this.nodeName = '#text'; this.nodeValue = value; }
    get nextSibling() { return Element.prototype.__lookupGetter__('nextSibling').call(this); }
    remove() { Element.prototype.remove.call(this); }
    replaceWith(node) { Element.prototype.replaceWith.call(this, node); }
}
test('visible chip rename/add/delete preserves other server node, focus and scroll', () => {
    const f = fixture(); const parent = new Element('DIV');
    const eco4 = new Element('DIV', 'v3s:4').append(new Text('old'));
    const eco5 = new Element('DIV', 'v3s:5').append(new Text('ECO5')); eco5.scrollTop = 81;
    parent.append(eco4).append(eco5);
    const next = new Element('DIV').append(new Element('DIV', 'v3s:4').append(new Text('renamed')))
        .append(new Element('DIV', 'v3s:5').append(new Text('ECO5'))).append(new Element('DIV', '4:2'));
    f.sandbox.morphDashboardChildren(parent, next);
    assert.equal(parent.childNodes[0], eco4); assert.equal(eco4.firstChild.nodeValue, 'renamed');
    assert.equal(parent.childNodes[1], eco5); assert.equal(eco5.scrollTop, 81);
    const removed = new Element('DIV').append(new Element('DIV', 'v3s:5').append(new Text('ECO5')));
    f.sandbox.morphDashboardChildren(parent, removed);
    assert.equal(parent.childNodes.length, 1); assert.equal(parent.firstChild, eco5);
});
test('row reconciliation keeps selected control and collapsed/expanded attributes', () => {
    const f = fixture(); const current = new Element('DIV'); current.setAttribute('class', 'clients-list hidden');
    const input = new Element('INPUT'); input.checked = true; current.append(input);
    const next = new Element('DIV'); next.setAttribute('class', 'clients-list hidden'); next.append(new Element('INPUT'));
    f.sandbox.morphDashboardNode(current, next);
    assert.equal(current.firstChild, input); assert.equal(input.checked, true);
    assert.equal(current.getAttribute('class'), 'clients-list hidden');
    next.setAttribute('class', 'clients-list'); f.sandbox.morphDashboardNode(current, next);
    assert.equal(current.getAttribute('class'), 'clients-list');
});
test('conditional element replacement keeps the insertion cursor valid', () => {
    const f = fixture(); const current = new Element('DIV').append(new Element('SPAN'));
    const next = new Element('DIV').append(new Element('BUTTON')).append(new Element('SPAN'));
    f.sandbox.morphDashboardChildren(current, next);
    assert.deepEqual(current.childNodes.map(node => node.tagName), ['BUTTON', 'SPAN']);
});

test('compact wire rows expand to independent copies stamped with their inbound id', () => {
    const { expand } = require('../static/dashboard_boot_cache.js');
    const shared = { email: 'a@x', enable: true, up: 1 };
    const payload = { wire: 2, client_table: [shared, { email: 'b@x', inbound_id: 9 }, 'odd'],
        inbounds: [{ server_id: 1, id: 7, client_refs: [0], client_stamp: true },
            { server_id: 1, id: 8, client_refs: [0], client_stamp: true },
            { server_id: 2, id: 9, client_refs: [1, 2] }] };
    expand(payload);
    assert.equal(payload.client_table, undefined);
    assert.deepEqual(payload.inbounds[0].clients, [{ email: 'a@x', enable: true, up: 1, inbound_id: 7 }]);
    assert.equal(payload.inbounds[1].clients[0].inbound_id, 8);
    assert.notEqual(payload.inbounds[0].clients[0], payload.inbounds[1].clients[0]);
    assert.deepEqual(payload.inbounds[2].clients, [{ email: 'b@x', inbound_id: 9 }, 'odd']);
    assert.equal('client_refs' in payload.inbounds[0], false);
    const v1 = { inbounds: [inbound(1, 2, 'x', [{ email: 'q@x' }])] };
    assert.equal(expand(v1), v1);
});
test('boot cache compaction is lossless and stores one row per identical account', () => {
    const { expand, compact } = require('../static/dashboard_boot_cache.js');
    const row = (inbound_id, extra = {}) => ({ email: 'a@x', up: 1, owner: { id: 3 }, inbound_id, ...extra });
    const inbounds = [inbound(1, 7, 'a', [row(7), { email: 'b@x', inbound_id: 7 }]),
        inbound(1, 8, 'b', [row(8)]), inbound(1, 9, 'c', [row(9, { up: 5 })]),
        inbound(2, 3, 'legacy', [{ email: 'l@x', inbound_id: 4 }]), inbound(2, 4, 'empty', [])];
    const packed = compact(JSON.parse(JSON.stringify(inbounds)));
    assert.equal(packed.client_table.length, 4);
    assert.deepEqual(packed.inbounds.map(ib => ib.client_refs), [[0, 1], [0], [2], [3], []]);
    assert.deepEqual(expand(packed).inbounds, inbounds);
});
test('a cache-provided revision is provisional until the server answers', () => {
    const f = fixture();
    const request = { controller: new AbortController() };
    f.live.active = request; f.live.lastAppliedRevision = 50; f.live.provisional = true;
    assert.equal(f.live.isCurrent(request, 3), true);
    f.live.applied({ revision: 3 }, 1);
    assert.equal(f.live.provisional, false);
    assert.equal(f.live.isCurrent(request, 2), false);
});
test('boot cache paints the stored snapshot without claiming freshness', async () => {
    const f = fixture();
    const { compact } = require('../static/dashboard_boot_cache.js');
    const stored = compact([inbound(4, 1, 'cached', [{ email: 'c@x', inbound_id: 1 }])]);
    f.sandbox.EveDashboardCache.load = async () => ({ revision: 41, servers: [], server_statuses: [],
        stats: {}, ...stored });
    assert.equal(await f.dashboard.paintFromBootCache(), true);
    assert.deepEqual(f.dashboard.data().map(ib => ib.clients[0].email), ['c@x']);
    assert.equal(f.dashboard.data()[0].clients[0].inbound_id, 1);
    // Template placeholders render as false here, i.e. a reseller view: the cached
    // revision is not adopted, so the first network read is a full revalidation.
    assert.equal(f.live.lastAppliedRevision, null);
    assert.equal(f.live.provisional, false);
    assert.equal(f.live.lastDashboardRefreshAt, null);
    f.sandbox.EveDashboardCache.load = async () => null;
    assert.equal(await f.dashboard.paintFromBootCache(), false);
});

test('a queued operation is polled every second while the watch is young', () => {
    const source = fs.readFileSync(path.join(root, 'static/dashboard.js'), 'utf8');
    const rule = source.match(/function clientJobPollDelay\([\s\S]*?\n    \}/);
    assert.ok(rule, 'clientJobPollDelay is missing');
    const next = vm.runInNewContext(`(${rule[0]})`);
    assert.equal(next(350, 0, 1), 525);
    assert.equal(next(787.5, 2000, 5), 1000);
    assert.equal(next(1000, 59999, 5), 1000);
    assert.equal(next(1000, 60000, 1), 1500);
    assert.equal(next(1000, 1000, 6), 1500);
    assert.equal(next(5000, 1000, 1), 1000);
    assert.equal(next(5000, 90000, 1), 4000);
});

// A v3 cookie-login server: GET /api/servers was answered before the web process
// had any capability evidence, so only the status list knows the generation.
function v3Fixture(supports = false, token = false) {
    const f = fixture();
    const run = code => vm.runInContext(code, f.sandbox);
    run(`allServers = [{ id: 7, name: 'panel', supports_v3_clients: ${supports}, has_api_token: ${token} }];`);
    const status = generation => run(`serverStatuses = ${generation === undefined ? '[]'
        : JSON.stringify([{ server_id: 7, client_api_generation: generation }])};`);
    return { f, run, status, isV3: () => run('_serverIsV3("7")') };
}

test('snapshot generation makes a server v3 and search shows one card per client', () => {
    const { run, status, isV3 } = v3Fixture();
    status('v3');
    assert.equal(isV3(), true);
    const html = run(`
        _buildV3ServerCard = (sid, inbounds) => ({ html: 'v3:' + sid + ':' + inbounds.length + ';' });
        _searchInboundCardShell = (inbound, key) => 'legacy:' + key + ';';
        _serverSyncHtml = () => '';
        mountExpandedCards = applyBulkSelectionToDOM = updateBulkUI = () => {};
        reconcileDashboardCards = value => { globalThis.painted = value; };
        updateInboundsFiltered([1, 2, 3].map(id => ({ server_id: 7, inbound_id: id,
            inbound: { remark: 'in' + id, protocol: 'vless', port: id, enable: true },
            client: { email: 'a@x' } })));
        globalThis.painted`);
    assert.equal(html, 'v3:7:3;');
});

test('unknown or missing status never flips a known v3 layout; legacy does', () => {
    const { status, isV3 } = v3Fixture();
    status('v3');
    assert.equal(isV3(), true);
    status('unknown');
    assert.equal(isV3(), true);
    status(undefined);
    assert.equal(isV3(), true);
    status('legacy');
    assert.equal(isV3(), false);
    status('unknown');
    assert.equal(isV3(), false);
});

test('without status evidence the server list decides, and an API token always wins', () => {
    for (const supports of [true, false]) {
        const { status, isV3 } = v3Fixture(supports);
        assert.equal(isV3(), supports);
        status('unknown');
        assert.equal(isV3(), supports);
    }
    const stale = v3Fixture(true);
    stale.status('legacy');
    assert.equal(stale.isV3(), false);
    const token = v3Fixture(false, true);
    token.status('legacy');
    assert.equal(token.isV3(), true);
});

// Add Client: the modal follows the queued job instead of closing on 202.
function addClientFixture() {
    const f = fixture();
    f.sandbox.crypto = require('node:crypto').webcrypto;
    const elements = new Map();
    const element = () => {
        const classes = new Set();
        return { value: '', checked: false, disabled: false, innerText: '', textContent: '', innerHTML: '',
            style: {}, dataset: {}, length: 0, appendChild() {}, add() {},
            classList: { add: (...n) => n.forEach(c => classes.add(c)),
                remove: (...n) => n.forEach(c => classes.delete(c)), contains: c => classes.has(c),
                toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)) } };
    };
    const get = id => {
        if (id === 'add-pricing-reseller') return null;
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
    };
    const button = element();
    button.innerText = 'Pay & Create';
    f.sandbox.document.getElementById = get;
    f.sandbox.document.querySelector = selector => (selector === '#add-client-modal .btn-primary' ? button : null);
    f.sandbox.document.createElement = element;
    get('add-client-modal').classList.add('hidden');
    const jobs = [], created = [], toasts = [];
    Object.assign(f.sandbox, {
        submitClientJob: (url, payload, id, email, accepted, onState) => new Promise((resolve, reject) => {
            jobs.push({ payload, resolve, reject, onState });
            accepted?.();
            onState?.('queued');
        }),
        showNewClientModal: client => created.push(client),
        showToast: (message, type) => toasts.push([message, type]),
        queueSilentServerRefresh: () => {}, loadPackages: () => {}, calculateCustomPrice: () => {},
        updateAddPriceDisplay: () => {}, _renderServerPick: () => {},
    });
    const open = () => {
        f.sandbox.openAddClientModal();
        get('add-client-email').value = 'user1';
        get('add-client-inbound-select').value = '{"server_id":1,"inbound_id":2}';
        get('add-client-inbound-multi').style.display = 'none';
        get('add-client-free-toggle').checked = true;
    };
    const finish = (job, body, status = 200) => job.resolve({ status,
        headers: { get: () => String(status) }, json: async () => body });
    const status = get('add-client-status');
    return { f, get, button, jobs, created, toasts, open, finish, status,
        hidden: () => get('add-client-modal').classList.contains('hidden'),
        submit: () => f.sandbox.submitAddClient() };
}

test('add client stays open after 202 and follows the job state', async () => {
    const a = addClientFixture();
    a.open();
    const done = a.submit();
    assert.equal(a.hidden(), false);
    assert.equal(a.button.disabled, true);
    assert.equal(a.status.classList.contains('hidden'), false);
    assert.match(a.status.textContent, /^Queued.*close this window/);
    a.jobs[0].onState('running');
    assert.match(a.status.textContent, /^Creating the account on the server/);
    a.finish(a.jobs[0], { success: true, client: { email: 'user1' } });
    await done;
    assert.equal(a.hidden(), true);
    assert.deepEqual(a.created, [{ email: 'user1' }]);
});

test('add client failures keep the form and allow a retry under a new operation id', async () => {
    for (const [body, status] of [
        [{ success: false, error: "Email 'user1' already exists on server" }, 200],
        [{ success: false, error: 'v3 add failed: email already exists' }, 502],
        [{ success: false, error: 'Unable to connect to panel for server' }, 502],
        [{ success: false, error: 'Panel response timeout for server' }, 504],
        [{ success: false, code: 'operation_rejected', error: 'Insufficient credit' }, 402],
        [{ success: false, code: 'client_job_cancelled' }, 200],
    ]) {
        const a = addClientFixture();
        a.open();
        const done = a.submit();
        a.finish(a.jobs[0], body, status);
        await done;
        assert.equal(a.hidden(), false);
        assert.equal(a.button.disabled, false);
        assert.equal(a.button.innerText, 'Pay & Create');
        assert.equal(a.get('add-client-email').value, 'user1');
        assert.ok(a.status.textContent.includes(body.error || 'cancelled'));
        a.submit();
        assert.notEqual(a.jobs[1].payload.operation_id, a.jobs[0].payload.operation_id);
    }
});

test('add client keeps the operation id when the outcome is unknown', async () => {
    const outcomes = [
        (a, job) => a.finish(job, { success: false, code: 'client_job_uncertain',
            error: 'The operation was interrupted. Check the account before trying again.' }),
        (a, job) => a.finish(job, { success: false, code: 'operation_in_progress', error: 'In progress' }, 409),
        (a, job) => a.finish(job, { success: false, error: 'ledger write failed', outcome_unknown: true }),
        (a, job) => a.finish(job, { success: false, error: 'Client operation ID already used' }, 409),
        (a, job) => job.reject(new Error('Failed to fetch')),
    ];
    for (const outcome of outcomes) {
        const a = addClientFixture();
        a.open();
        const done = a.submit();
        outcome(a, a.jobs[0]);
        await done;
        assert.equal(a.hidden(), false);
        assert.equal(a.button.disabled, false);
        assert.match(a.status.textContent, /Check the account before trying again/);
        assert.equal(a.toasts.at(-1)[1], 'error');
        a.submit();
        assert.equal(a.jobs[1].payload.operation_id, a.jobs[0].payload.operation_id);
    }
});

test('add client pricing change keeps the open modal ready for a new confirmation', async () => {
    const a = addClientFixture();
    a.open();
    const done = a.submit();
    a.finish(a.jobs[0], { success: false, code: 'pricing_changed' }, 409);
    await done;
    assert.equal(a.hidden(), false);
    assert.equal(a.button.disabled, false);
    assert.match(a.status.textContent, /updated price/);
});

test('a reopened add client modal is not touched by the old job', async () => {
    const a = addClientFixture();
    a.open();
    const first = a.submit();
    a.f.sandbox.closeAddClientModal();
    a.open();
    assert.equal(a.button.disabled, false);
    assert.equal(a.status.textContent, '');
    assert.equal(a.status.classList.contains('hidden'), true);
    a.jobs[0].onState('running');
    a.finish(a.jobs[0], { success: false, error: 'boom' });
    await first;
    assert.equal(a.status.textContent, '');
    assert.equal(a.hidden(), false);
    assert.deepEqual(a.created, []);
    assert.deepEqual(a.toasts.at(-1), ['boom', 'error']);
});

test('an add client job finishing after X still opens the new client modal', async () => {
    const a = addClientFixture();
    a.open();
    const done = a.submit();
    a.f.sandbox.closeAddClientModal();
    a.finish(a.jobs[0], { success: true, client: { email: 'user1' } });
    await done;
    assert.equal(a.created.length, 1);
    assert.equal(a.hidden(), true);
});

test('server reachability notes show bad fresh states only and expire', async () => {
    const f = fixture();
    const run = code => vm.runInContext(code, f.sandbox);
    const node = { attributes: { 'data-reach-server': '1' }, title: '', textContent: '', className: 'hidden',
        getAttribute(name) { return this.attributes[name]; } };
    f.sandbox.document.querySelectorAll = selector => selector === '[data-reach-server]' ? [node] : [];
    run('Date.now = () => globalThis.clock');
    f.sandbox.clock = 1000000;
    const servers = { 1: { state: 'iran_blocked', since: '2026-01-01T00:00:00Z', stale: false },
        2: { state: 'iran_access', stale: false }, 3: { state: 'down', stale: true },
        4: { state: 'healthy', stale: false } };
    const urls = [];
    f.sandbox.fetch = async url => { urls.push(url);
        return { ok: true, json: async () => ({ success: true, servers }) }; };
    await run('loadReachability()');
    assert.deepEqual(urls, ['/api/servers/reachability-settings']);
    assert.equal(node.textContent, 'Filtered in Iran');
    assert.equal(node.className, 'status-pill inactive');
    assert.match(node.title, /^Since /);
    assert.match(run('_serverReachHtml(2)'), /class="status-pill warning"[^>]*>Iran access</);
    for (const sid of [3, 4, 5]) assert.match(run(`_serverReachHtml(${sid})`), /class="hidden"[^>]*><\/span>/);

    f.sandbox.fetch = async () => { throw new Error('offline'); };
    f.sandbox.clock += 44 * 60 * 1000;
    await run('loadReachability()');
    assert.equal(node.textContent, 'Filtered in Iran');
    f.sandbox.clock += 2 * 60 * 1000;
    await run('loadReachability()');
    assert.equal(node.textContent, '');
    assert.equal(node.className, 'hidden');
});

test('a returning tab refetches reachability only after five minutes, never for resellers', async () => {
    const f = fixture();
    const run = code => vm.runInContext(code, f.sandbox);
    const urls = [];
    f.sandbox.fetch = async url => { urls.push(url); return { ok: false, json: async () => ({}) }; };
    run('dashboardLive.resumeVisible = () => {}; Date.now = () => globalThis.clock');
    const visits = () => urls.filter(url => url.includes('reachability')).length;
    f.sandbox.clock = 1000000;
    f.events.visibilitychange();
    f.sandbox.clock += 4 * 60 * 1000;
    f.events.visibilitychange();
    assert.equal(visits(), 1);
    f.sandbox.clock += 60 * 1000;
    f.events.visibilitychange();
    assert.equal(visits(), 2);

    const reseller = fixture(true, 'reseller');
    reseller.sandbox.fetch = async url => { urls.push(url); return { ok: false }; };
    await vm.runInContext('loadReachability()', reseller.sandbox);
    assert.equal(visits(), 2);
});

const account = (totalGB, expiryTimestamp, up = 0) => ({ email: 'bob', totalGB, expiryTimestamp, up, down: 0 });
const pendingRenewal = (used = 0) => ({ cache_pending: true,
    mutation: { server_id: 4, email: 'bob', snapshot_revision: 0 },
    client_state: { email: 'bob', enable: true, total_bytes: 200, expiry_time: 9000, used_up: used, used_down: 0 } });
const shown = f => f.dashboard.data()[0].clients[0];

test('a renewal answered before the cache write is not undone by an older row', () => {
    const f = fixture();
    f.dashboard.applySnapshotFull(payload(1, [inbound(4, 1, 'a', [account(100, 5000, 40)])]));
    f.dashboard.applyClientMutation(pendingRenewal(40), { serverId: 4, inboundId: 1, email: 'bob' });
    assert.equal(shown(f).totalGB, 200);
    // A delta that still carries the old terms, then a full reload that does too.
    f.dashboard.applySnapshotDelta(payload(2, [inbound(4, 1, 'a', [account(100, 5000, 41)])], 'delta'));
    assert.equal(shown(f).totalGB, 200);
    // A delta without this inbound says nothing about it.
    f.dashboard.applySnapshotDelta(payload(3, [inbound(5, 1)], 'delta'));
    f.dashboard.applySnapshotFull(payload(4, [inbound(4, 1, 'a', [account(100, 5000, 41)])]));
    assert.equal(shown(f).totalGB, 200);
    assert.equal(shown(f).expiryTimestamp, 9000);
    // Once a snapshot carries the new terms, later changes are believed again.
    f.dashboard.applySnapshotFull(payload(5, [inbound(4, 1, 'a', [account(200, 9000, 42)])]));
    f.dashboard.applySnapshotFull(payload(6, [inbound(4, 1, 'a', [account(300, 9900)])]));
    assert.equal(shown(f).totalGB, 300);
});

test('a pending traffic reset is held, and another change to the account replaces it', () => {
    const f = fixture();
    const reset = pendingRenewal(0);
    Object.assign(reset.client_state, { total_bytes: 100, expiry_time: 5000 });
    f.dashboard.applySnapshotFull(payload(1, [inbound(4, 1, 'a', [account(100, 5000, 40)])]));
    f.dashboard.applyClientMutation(reset, { serverId: 4, inboundId: 1, email: 'bob' });
    f.dashboard.applySnapshotFull(payload(2, [inbound(4, 1, 'a', [account(100, 5000, 40)])]));
    assert.equal(shown(f).up, 0);
    f.dashboard.applyClientMutation({ mutation: { server_id: 4, email: 'bob' },
        client_state: { ...reset.client_state, enable: false } }, { serverId: 4, inboundId: 1 });
    f.dashboard.applySnapshotFull(payload(3, [inbound(4, 1, 'a', [account(100, 5000, 7)])]));
    assert.equal(shown(f).up, 7);
});
